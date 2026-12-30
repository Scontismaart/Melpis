import pytest
import asyncio
from types import SimpleNamespace
from pathlib import Path
import yaml

from src.core.documenti.embedding_contract import service_token
from src.core.documenti.embedding_instance import instance_lock
from src.core.documenti.embedding_service import worker_ready


def test_secret_file_is_bounded_and_ambiguous_configuration_is_rejected(
    monkeypatch, tmp_path
):
    path = tmp_path / "synthetic-secret"
    path.write_text("x" * 40 + "\n")
    monkeypatch.delenv("MELPIS_EMBEDDING_TOKEN", raising=False)
    monkeypatch.setenv("MELPIS_EMBEDDING_TOKEN_FILE", str(path))
    assert service_token() == "x" * 40
    monkeypatch.setenv("MELPIS_EMBEDDING_TOKEN", "y" * 40)
    with pytest.raises(ValueError, match="embedding_configuration_invalid"):
        service_token()
    monkeypatch.delenv("MELPIS_EMBEDDING_TOKEN")
    for value in ["x" * 257, "x" * 31, "x" * 40 + "\nextra", "x" * 256 + "\n\r\n"]:
        path.write_bytes(value.encode("ascii"))
        with pytest.raises(ValueError, match="embedding_configuration_invalid"):
            service_token()


def test_instance_fence_prevents_second_owner_and_releases_on_exit(tmp_path):
    path = tmp_path / "instance"
    with instance_lock(path):
        with pytest.raises(RuntimeError, match="embedding_instance_already_running"):
            with instance_lock(path):
                pytest.fail("second model owner admitted")
    with instance_lock(path):
        pass


@pytest.mark.asyncio
async def test_health_recovers_after_caller_timeout_while_startup_finishes():
    startup = asyncio.create_task(asyncio.sleep(0))
    worker = SimpleNamespace(process=SimpleNamespace(returncode=None), starting=startup)
    assert not worker_ready(worker)
    await startup
    # A completed handshake establishes readiness without a new request.
    assert worker_ready(worker)
    worker.process.returncode = 1
    assert not worker_ready(worker)


@pytest.mark.asyncio
async def test_completed_cold_start_after_timeout_never_spawns_second_model(
    monkeypatch,
):
    from src.core.documenti.isolated import LocalWorker

    worker = LocalWorker("embed_onnx")
    release = asyncio.Event()
    starts = []

    async def start():
        starts.append(1)
        worker.process = SimpleNamespace(returncode=None)
        await release.wait()

    monkeypatch.setattr(worker, "_start", start)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(worker.ensure_started(), 0.01)
    release.set()
    await worker.starting
    await asyncio.gather(*(worker.ensure_started() for _ in range(8)))
    assert starts == [1]
    assert worker.starting is None


def test_candidate_deployment_uses_one_private_encoder_and_no_caller_fallback():
    root = Path(__file__).resolve().parents[2]
    candidate = yaml.safe_load((root / "compose.inf01.candidate.yml").read_text(encoding="utf-8"))
    services = candidate["services"]
    assert candidate["networks"]["embedding_private"]["internal"] is True
    encoder = services["embedding"]
    assert encoder["networks"] == ["embedding_private"]
    assert "ports" not in encoder
    assert encoder["command"][encoder["command"].index("--workers") + 1] == "1"
    assert encoder["command"][encoder["command"].index("--limit-concurrency") + 1] == "32"
    assert encoder["mem_limit"] == "1536m"
    assert encoder["read_only"] is True
    assert set(services) == {"api", "embedding"}
    assert services["api"]["environment"]["MELPIS_EMBEDDING_BACKEND"] == "shared"
    assert services["api"]["environment"]["MELPIS_EMBEDDING_ENGINE"] == "onnx"
    assert services["api"]["secrets"] == ["embedding_token"]
    assert "embedding_private" in services["api"]["networks"]


def test_compose_worker_and_network_isolation():
    root = Path(__file__).resolve().parents[2]
    base = yaml.safe_load((root / "compose.production.yml").read_text(encoding="utf-8"))
    services = base["services"]
    assert set(services) == {"caddy", "api", "web", "supervisor", "valkey"}
    assert services["valkey"]["networks"] == ["cache_private"]
    assert base["networks"]["cache_private"]["internal"] is True
    assert "cache_private" in services["api"]["networks"]
    assert "cache_private" not in services["web"]["networks"]
    import ipaddress
    ip = services["caddy"]["networks"]["app_internal"]["ipv4_address"]
    subnet = base["networks"]["app_internal"]["ipam"]["config"][0]
    assert ipaddress.ip_address(ip) not in ipaddress.ip_network(subnet["ip_range"])
    api = services["api"]
    assert api["read_only"] is True
    assert api["environment"]["CREWAI_STORAGE_DIR"] == "/tmp/crew"
    assert "/tmp" in api["tmpfs"]
    private = next(m for m in api["tmpfs"] if m.startswith("/home/appuser/.local/share/crewai:"))
    assert set(private.split(":", 1)[1].split(",")) == {
        "size=16m", "uid=1000", "gid=1000", "mode=0700", "noexec", "nosuid", "nodev",
    }
    assert api["environment"]["TRUSTED_PROXY_CIDRS"] == ip + "/32"
    assert api["environment"]["MELPIS_COMPOSE_RUNTIME"] == "true"
    assert api["command"][api["command"].index("--workers") + 1] == "1"
    assert "env_file" not in services["supervisor"]
    assert services["supervisor"]["secrets"] == ["supervisor_dsn"]
    assert "reap.ok" in str(services["supervisor"]["healthcheck"])
    for name in ("caddy", "web", "api", "supervisor", "valkey"):
        logging_cfg = services[name].get("logging") or {}
        assert logging_cfg.get("driver") == "json-file", name
        assert logging_cfg.get("options", {}).get("max-size") == "10m", name
        assert str(logging_cfg.get("options", {}).get("max-file")) == "3", name
