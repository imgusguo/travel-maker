"""Exercise the built frontend image on an isolated network with two HTTP fixtures.

No project containers, credentials or volumes are used. A failure exits nonzero
and the finally block removes only resources carrying this run's unique label.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
TARGET = "/api/dns/probe%2Fkeep?tag=first&tag=second&encoded=a%2Fb%20c&empty=&plus=a+b"
LABEL = "travel-maker.dns-regression"


def docker(*args, check=True):
    try:
        process = subprocess.run(["docker", *args], capture_output=True, text=True,
                                 encoding="utf-8", timeout=30)
    except subprocess.TimeoutExpired:
        if check:
            raise
        return subprocess.CompletedProcess(args, 124, stdout="", stderr="Docker command timed out")
    if check and process.returncode:
        raise RuntimeError(f"docker {args[0]} failed ({process.returncode}): {process.stderr.strip()}")
    return process


def inspect_container(name):
    # Select only safe fields; never dump container environments.
    template = ('{"image":{{json .Image}},"started_at":{{json .State.StartedAt}},'
                '"pid":{{.State.Pid}},"restart_count":{{.RestartCount}}}')
    return json.loads(docker("inspect", "--format", template, name).stdout)


def container_ip(name, network):
    networks = json.loads(docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", name).stdout)
    return networks[network]["IPAddress"]


def validate_fixture(body, instance):
    if body != {"data_origin": "FIXTURE", "business_end_to_end": False,
                "instance": instance, "request_target": TARGET}:
        raise AssertionError(f"Wrong fixture identity, path or query: {body}")


def proxy_get(url, timeout):
    # Bypass any host proxy settings for this loopback-only test.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return {"http_status": response.status, "body": json.loads(response.read())}
    except urllib.error.HTTPError as exc:
        return {"http_status": exc.code, "body": exc.read().decode(errors="replace")[:500]}
    except (OSError, urllib.error.URLError) as exc:
        return {"http_status": None, "error": type(exc).__name__}


def wait_proxy(url, instance, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = proxy_get(url, min(4, max(0.05, deadline - time.monotonic())))
        if result["http_status"] == 200:
            validate_fixture(result["body"], instance)
            return result
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    raise AssertionError("Initial fixture proxy did not become available")


def direct_get(frontend, instance):
    result = docker("exec", frontend, "wget", "-qO-", "-T", "2", "http://backend:8000" + TARGET)
    body = json.loads(result.stdout)
    validate_fixture(body, instance)
    return {"exit_code": result.returncode, "http_status": 200, "body": body}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frontend-image", default="travel-maker-frontend:p0-01")
    parser.add_argument("--fixture-image", default="travel-maker-backend:p0-01")
    parser.add_argument("--expected-config", type=Path, default=ROOT / "frontend/nginx.conf")
    parser.add_argument("--recovery-seconds", type=float, default=15)
    parser.add_argument("--evidence", type=Path, default=ROOT / ".local/proxy-dns-verification.json")
    options = parser.parse_args()
    if not 1 <= options.recovery_seconds <= 60:
        parser.error("--recovery-seconds must be between 1 and 60")

    run_id = uuid4().hex[:12]
    network = f"tm-r01-{run_id}"
    old, new, frontend = [f"{network}-{suffix}" for suffix in ("old", "new", "frontend")]
    created = []
    network_created = False
    evidence = {
        "scenario": "isolated-backend-address-change", "result": "FAIL",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "real_application_test": False, "request_target": TARGET,
        "recovery_window_seconds": options.recovery_seconds,
        "frontend_image": options.frontend_image, "fixture_image": options.fixture_image,
        "temporary_network": network, "temporary_containers": [old, new, frontend],
        "restart_or_reload_commands_sent": 0, "attempts": [],
    }
    try:
        # Inspect images before creating resources; do not implicitly pull arbitrary images.
        expected_image = docker("image", "inspect", "--format", "{{.Id}}", options.frontend_image).stdout.strip()
        docker("image", "inspect", "--format", "{{.Id}}", options.fixture_image)
        docker("network", "create", "--label", f"{LABEL}={run_id}", network)
        network_created = True

        def start_stub(name, instance):
            created.append(name)
            docker("run", "-d", "--name", name, "--label", f"{LABEL}={run_id}",
                   "--network", network, "--network-alias", "backend",
                   "--mount", f"type=bind,src={ROOT / 'scripts/fixtures/dns_http_stub.py'},dst=/fixture.py,readonly",
                   "-e", f"FIXTURE_INSTANCE={instance}", "--entrypoint", "python", options.fixture_image, "/fixture.py")

        start_stub(old, "old")
        created.append(frontend)
        docker("run", "-d", "--name", frontend, "--label", f"{LABEL}={run_id}",
               "--network", network, "-p", "127.0.0.1::80", options.frontend_image)
        ports = json.loads(docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", frontend).stdout)
        evidence["published_ports"] = ports
        if not ports.get("80/tcp"):
            raise AssertionError(f"Docker did not publish the temporary HTTP port: {ports}")
        port = ports["80/tcp"][0]["HostPort"]
        url = f"http://127.0.0.1:{port}{TARGET}"
        evidence["proxy_url"] = url
        evidence["initial_proxy"] = wait_proxy(url, "old", 15)
        evidence["nginx_version"] = docker("exec", frontend, "nginx", "-v").stderr.strip()
        syntax = docker("exec", frontend, "nginx", "-t")
        evidence["nginx_config_check"] = {"exit_code": syntax.returncode, "output": syntax.stderr.strip()}
        current_config = docker("exec", frontend, "cat", "/etc/nginx/conf.d/default.conf").stdout.encode()
        source_hash = hashlib.sha256(options.expected_config.read_bytes()).hexdigest()
        actual_hash = hashlib.sha256(current_config).hexdigest()
        evidence["config_sha256"] = {"source": source_hash, "running_container": actual_hash}
        if source_hash != actual_hash:
            raise AssertionError("The tested frontend image does not contain the expected source configuration")
        before = inspect_container(frontend)
        if before["image"] != expected_image:
            raise AssertionError("Running frontend image ID does not match the selected image")
        evidence["frontend_before"] = before
        evidence["nginx_processes_before"] = docker("top", frontend, "-eo", "pid,ppid,args").stdout.strip()
        evidence["old_ip"] = container_ip(old, network)
        # Keep old alive while allocating new: Docker cannot reuse its occupied IP.
        start_stub(new, "new")
        evidence["new_ip"] = container_ip(new, network)
        if evidence["new_ip"] == evidence["old_ip"]:
            raise AssertionError("Address did not change; this is not a DNS address-change test")
        docker("rm", "-f", old)
        created.remove(old)
        changed_at = time.monotonic()
        # Assert that the replacement server is directly usable under the same alias.
        direct_deadline = changed_at + 5
        while True:
            try:
                evidence["direct_service_name"] = direct_get(frontend, "new")
                break
            except (RuntimeError, json.JSONDecodeError):
                if time.monotonic() >= direct_deadline:
                    raise
                time.sleep(0.1)
        direct_ready_at = time.monotonic()
        evidence["direct_ready_ms_after_removal"] = round((direct_ready_at - changed_at) * 1000, 2)
        deadline = direct_ready_at + options.recovery_seconds
        while time.monotonic() < deadline:
            result = proxy_get(url, min(4, max(0.05, deadline - time.monotonic())))
            result["elapsed_ms_from_direct_ready"] = round((time.monotonic() - direct_ready_at) * 1000, 2)
            evidence["attempts"].append(result)
            if result["http_status"] == 200:
                validate_fixture(result["body"], "new")
                if time.monotonic() > deadline:
                    raise AssertionError("Recovered outside the declared time window")
                evidence["recovery_ms_from_direct_ready"] = result["elapsed_ms_from_direct_ready"]
                evidence["recovery_ms_from_old_removal"] = round((time.monotonic() - changed_at) * 1000, 2)
                evidence["recovered_proxy"] = result
                break
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        else:
            raise AssertionError(f"Proxy did not recover within {options.recovery_seconds}s after direct service success")
        # A cached 200/old body or a manual reload cannot satisfy these assertions.
        for _ in range(3):
            result = proxy_get(url, 4)
            if result["http_status"] != 200:
                raise AssertionError("Proxy recovery was not stable")
            validate_fixture(result["body"], "new")
        evidence["stable_followup_successes"] = 3
        evidence["frontend_after"] = inspect_container(frontend)
        evidence["nginx_processes_after"] = docker("top", frontend, "-eo", "pid,ppid,args").stdout.strip()
        if evidence["frontend_before"] != evidence["frontend_after"]:
            raise AssertionError("Frontend container changed or restarted during the test")
        if evidence["nginx_processes_before"] != evidence["nginx_processes_after"]:
            raise AssertionError("Nginx master/worker processes changed during the test")
        evidence["path_and_query_preserved"] = True
        evidence["result"] = "PASS"
    except Exception as exc:
        evidence["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        cleanup = []
        for name in reversed(created):
            # Only this run's explicit resource names, checked against its label.
            label = docker("inspect", "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}', name, check=False)
            if label.returncode == 0 and label.stdout.strip() == run_id:
                result = docker("rm", "-f", name, check=False)
                cleanup.append({"resource": name, "exit_code": result.returncode})
            elif label.returncode != 1:
                cleanup.append({"resource": name, "exit_code": 1, "error": "ownership label check failed"})
            else:
                cleanup.append({"resource": name, "exit_code": 0, "already_absent": True})
        if network_created:
            result = docker("network", "rm", network, check=False)
            cleanup.append({"resource": network, "exit_code": result.returncode})
        evidence["cleanup"] = cleanup
        remaining = docker("ps", "-aq", "--filter", f"label={LABEL}={run_id}", check=False)
        remaining_network = docker("network", "ls", "-q", "--filter", f"label={LABEL}={run_id}", check=False)
        evidence["cleanup_complete"] = (all(item["exit_code"] == 0 for item in cleanup)
                                        and remaining.returncode == remaining_network.returncode == 0
                                        and not remaining.stdout.strip() and not remaining_network.stdout.strip())
        if not evidence["cleanup_complete"]:
            evidence["result"] = "FAIL"
        options.evidence.parent.mkdir(parents=True, exist_ok=True)
        options.evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"result": evidence["result"], "old_ip": evidence.get("old_ip"),
                      "new_ip": evidence.get("new_ip"),
                      "recovery_ms": evidence.get("recovery_ms_from_direct_ready"),
                      "cleanup_complete": evidence["cleanup_complete"],
                      "error": evidence.get("error"), "evidence": str(options.evidence)}, ensure_ascii=False))
    return 0 if evidence["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
