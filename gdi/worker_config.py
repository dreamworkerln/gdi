"""Registered workflow selectors and legacy stages; requests never supply commands."""

import math
import ipaddress
import os
import re
from pathlib import Path, PurePosixPath

from .ci_protocol import identifier
from .exchange import decode, digest, encode, hex_value
from .git import GdiError
from .transport import validate_url


def relative_path(value):
    if (not isinstance(value, str) or not value or '\\' in value or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or PurePosixPath(value).is_absolute() or '..' in value.split('/')):
        raise GdiError("profile paths must stay inside the job checkout")
    return value


def seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise GdiError("timeouts/poll intervals must be positive finite numbers")
    return value


def directory(kind):
    base = os.environ.get("XDG_" + kind.upper() + "_HOME")
    return Path(base).expanduser().resolve() / "gdi" if base else Path.home() / (".cache" if kind == "cache" else ".local/state") / "gdi"



def workflow_config(value):
    allowed = {"path", "event", "job", "executable", "platforms", "inputs", "vars", "secrets", "repository", "artifact_server_port", "artifact_server_addr", "act_version", "docker_executable"}
    if not isinstance(value, dict) or set(value) - allowed:
        raise GdiError("invalid workflow fields")
    port = value.setdefault("artifact_server_port", 34567)
    if type(port) is not int or not 1 <= port <= 65535:
        raise GdiError("artifact_server_port must be between 1 and 65535")
    address = value.setdefault("artifact_server_addr", "127.0.0.1")
    try:
        if not isinstance(address, str) or ipaddress.ip_address(address).version != 4:
            raise ValueError()
    except ValueError as exc:
        raise GdiError("artifact_server_addr must be an IPv4 address reachable from runner jobs") from exc
    relative_path(value.setdefault("path", ".github/workflows"))
    event = value.setdefault("event", "push")
    if not isinstance(event, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", event):
        raise GdiError("invalid workflow event")
    for key, default in (("executable", "act"), ("job", ""), ("repository", "")):
        text = value.setdefault(key, default)
        if not isinstance(text, str) or "\x00" in text or (key == "executable" and not text):
            raise GdiError("invalid workflow " + key)
    if value["repository"] and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value["repository"]):
        raise GdiError("workflow repository must be owner/repository")
    version = value.setdefault("act_version", "0.2.89")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise GdiError("act_version must be a pinned semantic version")
    docker = value.setdefault("docker_executable", "docker")
    if not isinstance(docker, str) or not docker or "\x00" in docker or ("/" in docker and not Path(docker).is_absolute()):
        raise GdiError("docker_executable must be absolute or a command in PATH")
    for key in ("platforms", "inputs", "vars"):
        mapping = value.setdefault(key, {"ubuntu-latest": "catthehacker/ubuntu:act-latest"} if key == "platforms" else {})
        if (not isinstance(mapping, dict) or any(not isinstance(k, str) or not k or '=' in k or "\x00" in k
                or not isinstance(v, str) or "\x00" in v or (key == "platforms" and not v)
                for k, v in mapping.items())):
            raise GdiError("workflow " + key + " must contain string keys/values")
    secrets = value.setdefault("secrets", [])
    if (not isinstance(secrets, list) or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
            for name in secrets) or len(set(secrets)) != len(secrets)):
        raise GdiError("workflow secrets must be unique environment variable names")
    return value


def load_config(path):
    config = decode(Path(path).expanduser().read_bytes())
    if type(config.get("config_version")) is int and config["config_version"] == 2:
        return global_config(config)
    allowed = {"config_version", "worker_id", "repositories", "poll_active_seconds", "poll_idle_max_seconds", "state_dir", "cache_dir", "labels"}
    if set(config) - allowed or type(config.get("config_version")) is not int or config["config_version"] != 1:
        raise GdiError("invalid worker config; expected config_version 1")
    identifier(config.get("worker_id"))
    from .scheduling import labels
    config['labels'] = labels(config.get('labels', []))
    config["poll_active_seconds"] = seconds(config.get("poll_active_seconds", 30))
    config["poll_idle_max_seconds"] = seconds(config.get("poll_idle_max_seconds", 120))
    if config["poll_idle_max_seconds"] < config["poll_active_seconds"]:
        raise GdiError("poll_idle_max_seconds must be >= poll_active_seconds")
    for key, kind in (("state_dir", "state"), ("cache_dir", "cache")):
        value = config.get(key, str(directory(kind)))
        if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
            raise GdiError(key + " must be an absolute path")
        config[key] = str(Path(value).expanduser().resolve())
    repos = config.get("repositories")
    if not isinstance(repos, list) or not repos:
        raise GdiError("worker needs at least one registered repository")
    ids, urls = set(), set()
    for repo in repos:
        if (not isinstance(repo, dict) or set(repo) != {"repository_id", "remote_url", "profiles"}
                or not hex_value(repo["repository_id"], 32)):
            raise GdiError("invalid registered repository")
        validate_url(repo["remote_url"])
        if repo["repository_id"] in ids or repo["remote_url"] in urls:
            raise GdiError("duplicate repository ID/URL in worker config")
        ids.add(repo["repository_id"]); urls.add(repo["remote_url"])
        if not isinstance(repo["profiles"], dict) or not repo["profiles"]:
            raise GdiError("registered repository has no profiles")
        for name, profile in repo["profiles"].items():
            identifier(name)
            if not isinstance(profile, dict) or set(profile) - {"timeout_seconds", "stages", "workflow", "artifacts", "env"}:
                raise GdiError("invalid profile fields (revision is computed, never configured)")
            profile["timeout_seconds"] = seconds(profile.get("timeout_seconds", 3600))
            env = profile.setdefault("env", {})
            if (not isinstance(env, dict) or any(not isinstance(k, str) or not k or '=' in k or '\x00' in k
                    or not isinstance(v, str) or '\x00' in v for k, v in env.items())):
                raise GdiError("profile env must contain string keys/values")
            if "workflow" in profile and "stages" in profile:
                raise GdiError("profile must select workflow or legacy stages, not both")
            if "stages" not in profile:
                profile["workflow"] = workflow_config(profile.get("workflow", {}))
            stages = profile.get("stages", [])
            if "stages" in profile and (not isinstance(stages, list) or not stages):
                raise GdiError("profile must have stages")
            names = set()
            for stage in stages:
                if not isinstance(stage, dict) or set(stage) - {"name", "argv", "cwd", "blocking", "timeout_seconds"}:
                    raise GdiError("invalid stage fields")
                identifier(stage.get("name"))
                if stage["name"] in names:
                    raise GdiError("duplicate stage name")
                names.add(stage["name"])
                argv = stage.get("argv")
                if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or '\x00' in a for a in argv) or not argv[0]:
                    raise GdiError("stage argv must be a non-empty list of strings")
                relative_path(stage.setdefault("cwd", "."))
                if type(stage.setdefault("blocking", True)) is not bool:
                    raise GdiError("stage blocking must be boolean")
                stage["timeout_seconds"] = seconds(stage.get("timeout_seconds", profile["timeout_seconds"]))
            if "stages" in profile and not any(stage["blocking"] for stage in stages):
                raise GdiError("profile requires at least one blocking stage")
            artifacts = profile.setdefault("artifacts", [])
            if not isinstance(artifacts, list):
                raise GdiError("artifacts must be a list")
            artifact_names = set()
            for artifact in artifacts:
                if not isinstance(artifact, dict) or set(artifact) != {"name", "path", "required"}:
                    raise GdiError("artifact needs name, path and required")
                if not isinstance(artifact["name"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", artifact["name"]) or artifact["name"] in artifact_names:
                    raise GdiError("invalid/duplicate artifact name")
                artifact_names.add(artifact["name"])
                if "workflow" in profile and artifact["name"] == "workflow-artifacts.zip":
                    raise GdiError("workflow-artifacts.zip is reserved for workflow uploads")
                relative_path(artifact["path"])
                if type(artifact["required"]) is not bool:
                    raise GdiError("artifact required must be boolean")
            # Publish only the digest. Secrets belong to inherited host environment, not env.
            if config['labels']:
                profile['worker_labels'] = config['labels']
            public = profile
            profile["revision"] = digest(encode(public))
    return config


def global_config(config):
    allowed = {"config_version", "worker_id", "remote_url", "poll_active_seconds", "poll_idle_max_seconds",
               "state_dir", "cache_dir", "timeout_seconds", "act_executable", "act_version", "docker_executable", "platforms", "workflow_vars", "secret_names", "artifact_server_port", "artifact_server_addr", "transport", "labels"}
    if set(config) - allowed:
        raise GdiError("invalid global worker config fields; repositories/profiles belong outside worker.json")
    identifier(config.get("worker_id"))
    from .scheduling import labels
    config['labels'] = labels(config.get('labels', []))
    validate_url(config.get("remote_url"))
    config["poll_active_seconds"] = seconds(config.get("poll_active_seconds", 30))
    config["poll_idle_max_seconds"] = seconds(config.get("poll_idle_max_seconds", 120))
    if config["poll_idle_max_seconds"] < config["poll_active_seconds"]:
        raise GdiError("poll_idle_max_seconds must be >= poll_active_seconds")
    for key, kind in (("state_dir", "state"), ("cache_dir", "cache")):
        value = config.get(key, str(directory(kind)))
        if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
            raise GdiError(key + " must be an absolute path")
        config[key] = str(Path(value).expanduser().resolve())
    config["timeout_seconds"] = seconds(config.get("timeout_seconds", 3600))
    workflow_vars = config.get("workflow_vars", {})
    if not isinstance(workflow_vars, dict) or any(
            not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name)
            or name.startswith("GITHUB_") or not isinstance(value, str) or "\x00" in value
            for name, value in workflow_vars.items()):
        raise GdiError("workflow_vars must map uppercase workflow variable names (excluding GITHUB_) to strings")
    workflow = workflow_config({"executable": config.get("act_executable", "act"),
                                "vars": workflow_vars,
                                "act_version": config.get("act_version", "0.2.89"), "docker_executable": config.get("docker_executable", "docker"),
                                "secrets": config.get("secret_names", []), "artifact_server_port": config.get("artifact_server_port", 34567),
                                "artifact_server_addr": config.get("artifact_server_addr", "127.0.0.1"),
                                **({"platforms": config["platforms"]} if "platforms" in config else {})})
    config["act_executable"] = workflow["executable"]
    config["act_version"] = workflow["act_version"]
    config["docker_executable"] = workflow["docker_executable"]
    config["platforms"] = workflow["platforms"]
    config["secret_names"] = workflow["secrets"]
    config["artifact_server_port"] = workflow["artifact_server_port"]
    config["artifact_server_addr"] = workflow["artifact_server_addr"]
    profile = {"workflow": workflow, "timeout_seconds": config["timeout_seconds"], "env": {}, "artifacts": []}
    if config['labels']:
        profile['worker_labels'] = config['labels']
    profile["revision"] = digest(encode(profile))
    config["execution_profile"] = profile
    options = config.setdefault("transport", {})
    if not isinstance(options, dict) or set(options) - {"connect_timeout_seconds", "timeout_seconds", "retries", "low_level_retries", "tpslimit"}:
        raise GdiError("invalid rclone transport options")
    for key, default in (("connect_timeout_seconds", 20), ("timeout_seconds", 300)):
        options[key] = seconds(options.get(key, default))
    options["tpslimit"] = seconds(options.get("tpslimit", 1))
    for key in ("retries", "low_level_retries"):
        value = options.setdefault(key, 1)
        if type(value) is not int or value < 1:
            raise GdiError("rclone retries must be positive integers")
    return config
