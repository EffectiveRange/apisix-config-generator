#!/usr/bin/env python3
"""Generate APISIX standalone routes from an OpenAPI document and routing map."""

import copy
import os
import re
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict
from urllib.error import URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen

import yaml
from context_logger import get_logger
from github import Auth, Github, GithubException
from requests import RequestException
from structlog.stdlib import BoundLogger

from config_generator.common import ENVIRONMENT_VARIABLE, ConfigError, mapping
from config_generator.security import SecurityProvider

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


class UpstreamConfig(TypedDict):
    type: str
    scheme: str
    nodes: dict[str, int]
    pass_host: str


class RouteConfig(TypedDict):
    id: str
    uri: str
    methods: list[str]
    upstream: UpstreamConfig
    plugins: NotRequired[dict[str, object]]


class StandaloneConfig(TypedDict):
    routes: list[RouteConfig]


@dataclass(frozen=True)
class Operation:
    path: str
    method: str
    definition: Mapping[str, object]


class ConfigGenerator(ABC):
    """Generate APISIX standalone configuration from routing and API documents."""

    def __init__(self) -> None:
        self._log: BoundLogger = get_logger(type(self).__name__)

    @abstractmethod
    def generate(self, routing: Mapping[str, object], spec: Mapping[str, object]) -> StandaloneConfig:
        """Validate documents and generate routes without modifying the inputs."""

    def load_document(self, source: str | Path, token: str | None = None) -> dict[str, object]:
        self._log.info("Loading document", source=str(source), token="present" if token else "absent")

        try:
            if isinstance(source, str) and source.startswith(("https://", "http://")):
                token = self._resolve_token(token) if token is not None else None
                asset_url = self._github_release_asset(source, token)
                request: str | Request = source

                if token is not None or asset_url is not None:
                    request = self._http_request(asset_url or source, token, "application/octet-stream")

                with urlopen(request, timeout=30) as response:
                    content = response.read().decode("utf-8-sig")
            else:
                content = Path(source).read_text(encoding="utf-8-sig")
            return mapping(yaml.safe_load(content), str(source))
        except (OSError, URLError, ValueError, yaml.YAMLError) as error:
            self._log.error("Document loading failed", error=str(error), source=str(source))
            raise

    def _http_request(self, source: str, token: str | None, accept: str) -> Request:
        request = Request(source, headers={"Accept": accept})

        if token is not None:
            # Release assets redirect to signed URLs that must not receive the token.
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        return request

    def _github_release_asset(self, source: str, token: str | None) -> str | None:
        url = urlsplit(source)

        if url.netloc.lower() != "github.com":
            return None

        match = re.fullmatch(r"/([^/]+)/([^/]+)/releases/download/([^/]+)/([^/]+)", url.path)
        if match is None:
            return None

        owner, repo, tag, asset_name = (unquote(part) for part in match.groups())
        repository_url = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"

        try:
            with Github(auth=Auth.Token(token) if token is not None else None, timeout=30) as github:
                release = github.get_repo(f"{owner}/{repo}").get_release(tag)

                for asset in release.get_assets():
                    if asset.name == asset_name:
                        return f"{repository_url}/releases/assets/{asset.id}"
        except (GithubException, RequestException) as error:
            raise ConfigError(f"GitHub release lookup failed: {error}") from error

        raise ConfigError(f"GitHub release asset {asset_name!r} not found in release {tag!r}")

    def _resolve_token(self, token: str) -> str:
        if re.fullmatch(ENVIRONMENT_VARIABLE, token):
            name = token[3:-2]
            if name not in os.environ:
                raise ConfigError(f"api.token environment variable {name} is not set")
            token = os.environ[name]
        elif "${" in token:
            raise ConfigError("api.token must use a complete environment placeholder: ${{NAME}}")
        if not re.fullmatch(r"[\x21-\x7e]+", token):
            raise ConfigError("api.token must be a nonempty token without whitespace or control characters")

        return token

    def generate_file(self, routing_path: Path, output_path: Path) -> None:
        routing = self.load_document(routing_path)

        try:
            api = mapping(routing.get("api"), "api")
            if not isinstance(source := api.get("spec"), str) or not source:
                raise ConfigError("api.spec must be a local path or HTTP(S) URL")

            spec_source: str | Path = source
            token: str | None = None

            if not source.startswith(("https://", "http://")):
                spec_source = routing_path.resolve().parent / source
            elif "token" in api:
                if not isinstance(value := api["token"], str):
                    raise ConfigError("api.token must be a string")
                token = value
        except (OSError, ValueError) as error:
            self._log.error(
                "Configuration generation failed", error=str(error), routing=str(routing_path), output=str(output_path)
            )
            raise

        config = self.generate(routing, self.load_document(spec_source, token=token))

        self.write_config(config, output_path)

    def write_config(self, config: StandaloneConfig, output_path: Path) -> None:
        try:
            self._write_config(config, output_path)
        except (OSError, ValueError, yaml.YAMLError) as error:
            self._log.error("Configuration writing failed", error=str(error), output=str(output_path))
            raise

    def _write_config(self, config: StandaloneConfig, output_path: Path) -> None:
        content = yaml.safe_dump(config, sort_keys=False) + "#END\n"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # APISIX only reloads complete files; replace rather than write in place.
        temporary: Path | None = None

        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=output_path.parent,
                prefix=output_path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as output:
                temporary = Path(output.name)
                output.write(content)
            temporary.replace(output_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

        self._log.info("Configuration written", output=str(output_path))


class OpenapiConfigGenerator(ConfigGenerator):
    """Generate APISIX routes for selected OpenAPI 3.x operations."""

    def __init__(self, security_provider: SecurityProvider) -> None:
        super().__init__()
        self._security_provider = security_provider

    def generate(self, routing: Mapping[str, object], spec: Mapping[str, object]) -> StandaloneConfig:
        try:
            return self._generate(routing, spec)
        except ValueError as error:
            self._log.error("Configuration generation failed", error=str(error))
            raise

    def _generate(self, routing: Mapping[str, object], spec: Mapping[str, object]) -> StandaloneConfig:
        services = mapping(routing.get("services"), "services")
        configured_routes = self._configured_routes(routing, services)

        self._log.info("Generating configuration", route_count=len(configured_routes))

        defaults = mapping(routing.get("plugins", {}), "plugins")
        available = self._operations(spec)
        routes: list[RouteConfig] = []
        matches: set[tuple[str, str]] = set()

        for operation_id, raw_settings in configured_routes.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", operation_id):
                raise ConfigError(
                    f"operationId {operation_id!r} must be a valid APISIX ID "
                    "(1-64 letters, digits, underscores or hyphens)"
                )

            if operation_id not in available:
                raise ConfigError(f"Unknown operationId: {operation_id}")

            settings = mapping(raw_settings, f"Route {operation_id}")
            if not isinstance(service := settings.get("service"), str) or service not in services:
                raise ConfigError(f"Route {operation_id} references unknown service: {service!r}")

            operation = available[operation_id]
            path, method = operation.path, operation.method
            uri = self._route_uri(path)
            # Parameter names do not distinguish otherwise identical route matches.
            if (match := (re.sub(r":[^/]+", ":", uri), method)) in matches:
                raise ConfigError(f"Duplicate route match: {method} {path}")

            matches.add(match)
            route: RouteConfig = {
                "id": operation_id,
                "uri": uri,
                "methods": [method],
                "upstream": self._upstream(services[service], service),
            }

            plugins = copy.deepcopy(defaults)
            plugins.update(mapping(settings.get("plugins", {}), f"Plugins for {operation_id}"))
            self._rewrite_path(services[service], settings, operation_id, uri, plugins)
            plugins.update(self._security_provider.generate(operation.definition, routing, spec, operation_id, plugins))

            if plugins:
                route["plugins"] = plugins

            routes.append(route)

            self._log.info("Route generated", operation_id=operation_id, method=method, uri=uri, service=service)

        self._log.info("Configuration generated", route_count=len(routes))
        return {"routes": routes}

    def _rewrite_path(
        self, raw_service: object, settings: Mapping[str, object], operation_id: str,
        uri: str, plugins: dict[str, object],
    ) -> None:
        service = mapping(raw_service, f"Service for {operation_id}")
        prefix = self._path_option(settings.get("base_path", service.get("base_path", "")), "base_path", operation_id)
        strip = self._path_option(
            settings.get("strip_prefix", service.get("strip_prefix", "")), "strip_prefix", operation_id
        )
        if strip and uri != strip and not uri.startswith(strip + "/"):
            raise ConfigError(f"Route {operation_id} strip_prefix must match complete leading path segments")
        if not prefix and not strip:
            return
        rewrite = mapping(plugins.get("proxy-rewrite", {}), f"proxy-rewrite for {operation_id}")
        if rewrite.keys() & {"uri", "regex_uri", "use_real_request_uri_unsafe"}:
            option = "strip_prefix" if strip else "base_path"
            raise ConfigError(f"Route {operation_id} {option} conflicts with proxy-rewrite URI settings")
        pattern = rf"^{re.escape(strip)}(?:/(.*))?$" if strip else "^/(.*)$"
        rewrite["regex_uri"] = [pattern, f"{prefix}/$1"]
        plugins["proxy-rewrite"] = rewrite

    def _path_option(self, value: object, name: str, operation_id: str) -> str:
        if not isinstance(value, str) or (
            value not in {"", "/"} and (
                not re.fullmatch(r"/[A-Za-z0-9._~/-]+", value)
                or any(segment in {"", ".", ".."} for segment in value.strip("/").split("/"))
                or "//" in value
            )
        ):
            raise ConfigError(
                f"Route {operation_id} {name} must be a static absolute path without empty or dot segments"
            )
        return value.rstrip("/")

    def _configured_routes(
        self, routing: Mapping[str, object], services: Mapping[str, object]
    ) -> dict[str, dict[str, object]]:
        routes = {
            operation_id: mapping(settings, f"Route {operation_id}")
            for operation_id, settings in mapping(routing.get("routes", {}), "routes").items()
        }
        associations: dict[str, str] = {}
        for name, raw_service in services.items():
            service = mapping(raw_service, f"Service {name}")
            if not isinstance(operation_ids := service.get("routes", []), list):
                raise ConfigError(f"Service {name} routes must be an array of operationIds")
            for operation_id in operation_ids:
                if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", operation_id):
                    raise ConfigError(f"Service {name} routes must contain valid APISIX operationIds")
                if operation_id in associations and associations[operation_id] != name:
                    raise ConfigError(f"Route {operation_id} is associated with conflicting services")
                associations[operation_id] = name
                settings = routes.setdefault(operation_id, {})
                if "service" in settings and settings["service"] != name:
                    raise ConfigError(f"Route {operation_id} is associated with conflicting services")
                settings["service"] = name
        if not routes:
            raise ConfigError("routes must not be empty")
        return routes

    def _operations(self, spec: Mapping[str, object]) -> dict[str, Operation]:
        if not isinstance(version := spec.get("openapi"), str) or not version.startswith("3."):
            raise ConfigError("api.spec must be an OpenAPI 3.x document")

        result: dict[str, Operation] = {}

        for path, raw_item in mapping(spec.get("paths"), "OpenAPI paths").items():
            if not path.startswith("/"):
                raise ConfigError(f"Invalid OpenAPI path: {path!r}")

            item = mapping(raw_item, f"Path {path}")
            if "$ref" in item:
                raise ConfigError(f"Path item $ref is not supported: {path}")

            for method, raw_operation in item.items():
                if method not in HTTP_METHODS:
                    continue

                operation = mapping(raw_operation, f"{method.upper()} {path}")

                if (operation_id := operation.get("operationId")) is None:
                    continue

                if not isinstance(operation_id, str) or not operation_id:
                    raise ConfigError(f"Invalid operationId for {method.upper()} {path}")

                if operation_id in result:
                    raise ConfigError(f"Duplicate operationId: {operation_id}")

                result[operation_id] = Operation(
                    path,
                    method.upper(),
                    operation,
                )

        return result

    def _route_uri(self, path: str) -> str:
        segments: list[str] = []

        for segment in path.split("/"):
            if parameter := re.fullmatch(r"\{([A-Za-z_][A-Za-z0-9_]*)}", segment):
                segments.append(f":{parameter[1]}")

            elif any(character in segment for character in "{}:*"):
                raise ConfigError(f"Unsupported path segment {segment!r} in {path}")

            else:
                segments.append(segment)

        return "/".join(segments)

    def _upstream(self, raw_service: object, name: str) -> UpstreamConfig:
        service = mapping(raw_service, f"Service {name}")

        if not isinstance(url := service.get("url"), str):
            raise ConfigError(f"Service {name} requires a URL")

        if placeholder := re.fullmatch(rf"(https?)://({ENVIRONMENT_VARIABLE})/?", url):
            scheme, node = placeholder[1], placeholder[2]
        else:
            if any(character in url for character in "${}"):
                raise ConfigError(
                    f"Service {name} environment URL must be "
                    "http://${{NAME}} or https://${{NAME}} with a valid environment variable name"
                )
            scheme, node = self._origin(url, name)
        return {"type": "roundrobin", "scheme": scheme, "nodes": {node: 1}, "pass_host": "pass"}

    def _origin(self, url: str, name: str) -> tuple[str, str]:
        parsed = urlsplit(url)
        host = parsed.hostname

        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ConfigError(f"Service {name} URL must be an HTTP(S) origin: {url}")

        if (port := parsed.port) is None:
            port = 443 if parsed.scheme == "https" else 80

        if port == 0 or any(character.isspace() for character in url):
            raise ConfigError(f"Invalid service {name} URL: {url}")

        if ":" in host:
            host = f"[{host}]"

        return parsed.scheme, f"{host}:{port}"


if __name__ == "__main__":
    from config_generator.cli import main

    sys.exit(main())
