"""Portainer client against a fake server (field sets of 2.45.5 and 2.39.9), TLS pinning
against a real loopback TLS server, and the agent install builder."""

import asyncio
import datetime as dt
import hashlib
import shlex
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

import httpx2 as httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from ferryway_central.nodes import commands
from ferryway_central.portainer import archive, install
from ferryway_central.portainer.client import (
    BackupWindow,
    PortainerClient,
    PortainerError,
    check_url,
    find_address,
    presented_certificate,
    split_image,
    strip_userinfo,
)
from tests.fake_portainer import (
    AZURE_PLANTED,
    EDGE_KEY_PLANTED,
    GIT_2_39,
    FakePortainer,
    endpoint,
    stack_record,
)
from tests.secrets_fixtures import GIT_SECRET, PORTAINER_KEY

URL = "https://portainer.example.test:9443"


def client(fake: FakePortainer, key: str = PORTAINER_KEY) -> PortainerClient:
    return PortainerClient(URL, key, transport=fake.transport())


@pytest.mark.parametrize("version", ["2.45.5", "2.39.9"])
async def test_environments_read_only_known_fields(version: str) -> None:
    fake = FakePortainer.with_node(version)
    async with client(fake) as c:
        assert await c.version() == version
        envs = await c.environments()
    assert [(e.id, e.type, e.supported) for e in envs] == [
        (1, 1, True),
        (2, 2, True),
        (3, 4, True),
        (4, 7, False),
    ]
    assert envs[2].status == 2, "an Edge Agent without heartbeat is down"
    assert envs[1].agent_version == version
    text = repr(envs)
    assert EDGE_KEY_PLANTED not in text and AZURE_PLANTED not in text


async def test_edge_agent_waits_for_its_tunnel_and_async_mode_is_refused() -> None:
    fake = FakePortainer.with_node()
    fake.endpoints = [endpoint(3, "edge", 4), endpoint(5, "edge-async", 4)]
    fake.endpoints[1]["Edge"] = {"AsyncMode": True}
    fake.engine_ids = {}
    async with client(fake) as c:
        edge, asynchronous = await c.environments()
        assert edge.supported and edge.status == 1 and not asynchronous.supported

        async def tunnel() -> None:
            await asyncio.sleep(0.2)
            fake.engine_ids = {3: "EDGE:ENGINE"}

        opening = asyncio.create_task(tunnel())
        assert await c.engine_of(edge) == "EDGE:ENGINE"
        await opening
        fake.engine_ids = {}
        with pytest.raises(PortainerError):
            await c.engine_of(edge)


async def test_wrong_key_and_unreachable() -> None:
    fake = FakePortainer.with_node()
    async with client(fake, key="ptr_wrong-key") as c:
        with pytest.raises(PortainerError) as err:
            await c.environments()
    assert err.value.code == "key_refused"
    fake.down = True
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await c.version()
    assert err.value.code == "unreachable"
    assert PORTAINER_KEY not in str(err.value)


async def test_only_portainers_own_404_says_that_something_is_gone() -> None:
    """A reverse proxy answers 404 by itself while Portainer restarts."""
    fake = FakePortainer.with_node()
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await c.raw_stack(4711)
    assert err.value.code == "not_found"
    for body in ({"text": "404 page not found"}, {"json": ["x"]}, {"json": {"error": "x"}}):
        answer = httpx.Response(404, **body)  # type: ignore[arg-type]
        fake.handle = lambda _r, a=answer: a  # type: ignore[method-assign,misc]
        async with client(fake) as c:
            with pytest.raises(PortainerError) as err:
                await c.raw_stack(4711)
            assert err.value.code == "unreachable", body
            with pytest.raises(PortainerError):
                await c.delete_stack(4711, 1)


@pytest.mark.parametrize("version", ["2.45.5", "2.39.9"])
async def test_stacks_and_git_credentials_stripped(version: str) -> None:
    fake = FakePortainer.with_node(version)
    fake.stacks = [stack_record(7, "app", 2, version=version, git=GIT_2_39)]
    fake.files = {7: "services: {}\n"}
    async with client(fake) as c:
        stacks = await c.stacks(2)
        assert await c.stacks(1) == []
        file = await c.stack_file(7)
    assert file == "services: {}\n"
    stack = stacks[0]
    assert (stack.id, stack.name, stack.project_path) == (7, "app", "/data/compose/7")
    assert stack.git is not None
    assert GIT_SECRET not in repr(stack.git) and GIT_SECRET not in str(stack.git.as_dict())
    assert stack.git.url == "http://git.example.test/team/app.git"
    assert stack.git.has_authentication is True
    assert "Password" not in str(stack.git.as_dict())


def test_url_rules() -> None:
    assert check_url("https://portainer.example.test:9443/", allow_http=False) == URL
    for bad in (
        "http://portainer.example.test:9000",
        "https://user:pw@portainer.example.test",
        "https://portainer.example.test/?x=1",
        "ftp://portainer.example.test",
        "portainer.example.test",
    ):
        with pytest.raises(PortainerError):
            check_url(bad, allow_http=False)
    assert check_url("http://192.0.2.5:9000", allow_http=True) == "http://192.0.2.5:9000"
    assert strip_userinfo("https://a:b@h.example.test/x") == ("https://h.example.test/x", True)


def test_split_image() -> None:
    assert split_image("ferryway-agent:dev") == ("ferryway-agent", "dev")
    assert split_image("registry.example.test:5000/team/agent:1.0") == (
        "registry.example.test:5000/team/agent",
        "1.0",
    )
    assert split_image("registry.example.test:5000/team/agent") == (
        "registry.example.test:5000/team/agent",
        "latest",
    )
    digest = "team/agent@sha256:" + "0" * 64
    assert split_image(digest) == (digest, None)


# --- install builder and install flow --------------------------------------------------------


def test_install_body_equals_the_pasted_command() -> None:
    spec = commands.agent_spec(
        image="ferryway-agent:dev",
        central_url="https://central.example.test:8443",
        token="test-only-token",  # noqa: S106
        ca_fingerprint="ab" * 32,
    )
    args = shlex.split(
        commands.run_command(
            image=spec.image,
            central_url=spec.env[commands.ENV_CENTRAL_URL],
            token="test-only-token",  # noqa: S106 - fake test value
            ca_fingerprint="ab" * 32,
        )
    )
    body = commands.create_body(spec)

    def values(flag: str) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args) if a == flag]

    assert body["Image"] == args[-1]
    assert body["Env"] == values("-e")
    assert [f"{k}={v}" for k, v in body["Labels"].items()] == values("--label")
    assert body["Labels"] == {"io.ferryway.component": "agent"}
    host = body["HostConfig"]
    assert host["Binds"] == values("-v")
    assert [host["RestartPolicy"]["Name"]] == values("--restart")
    assert host["CapDrop"] == values("--cap-drop") == ["ALL"]
    assert host["SecurityOpt"] == values("--security-opt") == ["no-new-privileges"]
    assert host["ReadonlyRootfs"] is True and "--read-only" in args
    assert values("--name") == [commands.CONTAINER_NAME]


def _spec() -> commands.AgentSpec:
    return commands.agent_spec(
        image="registry.example.test/ferryway-agent@sha256:" + "1" * 64,
        central_url="https://central.example.test:8443",
        token="test-only-token",  # noqa: S106
        ca_fingerprint="ab" * 32,
    )


async def test_install_pulls_creates_and_starts() -> None:
    fake = FakePortainer.with_node()
    async with client(fake) as c:
        cid = await install.install_agent(c, 2, _spec())
    assert cid == "f" * 64
    assert fake.bodies["pull"] == {
        "fromImage": "registry.example.test/ferryway-agent@sha256:" + "1" * 64
    }
    assert fake.bodies["create"]["Labels"] == {"io.ferryway.component": "agent"}
    assert ("POST", f"/api/endpoints/2/docker/containers/{'f' * 64}/start") in fake.requests
    assert fake.containers[commands.CONTAINER_NAME]["state"] == "running"


async def test_start_400_falls_back_to_restart() -> None:
    fake = FakePortainer.with_node("2.39.9")
    fake.start_status = 400  # Portainer Agent 2.39.x (K9)
    async with client(fake) as c:
        await install.install_agent(c, 2, _spec())
    assert ("POST", f"/api/endpoints/2/docker/containers/{'f' * 64}/restart") in fake.requests
    assert fake.containers[commands.CONTAINER_NAME]["state"] == "running"


async def test_start_failure_removes_the_container() -> None:
    fake = FakePortainer.with_node()
    fake.start_status = 500
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await install.install_agent(c, 2, _spec())
    assert err.value.code == "http_500"
    assert fake.containers == {}
    _sub, params = fake.bodies["deleted"][0]
    assert params == {"force": "true", "v": "true"}


async def test_existing_container_and_pull_errors() -> None:
    fake = FakePortainer.with_node()
    fake.containers[commands.CONTAINER_NAME] = {"state": "running"}
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await install.install_agent(c, 2, _spec())
    assert err.value.code == "agent_container_exists" and err.value.status == 409
    fake = FakePortainer.with_node()
    fake.pull_lines = [{"status": "Pulling"}, {"errorDetail": {"message": "x"}, "error": "x"}]
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await install.install_agent(c, 2, _spec())
    assert err.value.code == "pull_failed"
    fake = FakePortainer.with_node()
    fake.pull_status = 404  # unknown digest (K9)
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await install.install_agent(c, 2, _spec())
    assert err.value.code == "not_found"


async def test_create_answer_without_json_removes_the_container() -> None:
    fake = FakePortainer.with_node()
    fake.create_answer = b"<html>proxy page</html>"
    async with client(fake) as c:
        with pytest.raises(PortainerError) as err:
            await install.install_agent(c, 2, _spec())
    assert err.value.code == "bad_answer"
    assert fake.containers == {}  # removed by name
    assert fake.bodies["deleted"][0][0] == f"/containers/{commands.CONTAINER_NAME}"


async def test_remove_agent_deletes_container_and_volume() -> None:
    fake = FakePortainer.with_node()
    fake.containers[commands.CONTAINER_NAME] = {"state": "running"}
    async with client(fake) as c:
        await install.remove_agent(c, 2)
        await install.remove_agent(c, 2)  # already gone: fine
    paths = [p for p, _ in fake.bodies["deleted"]]
    assert f"/containers/{commands.CONTAINER_NAME}" in paths
    assert f"/volumes/{commands.STATE_VOLUME}" in paths


# --- TLS: pinned certificate (K11) -----------------------------------------------------------


def _self_signed(tmp: Path, name: str) -> tuple[str, Path, Path]:
    """A certificate like Portainer's generated one: self-signed, CA:FALSE, SAN localhost and
    0.0.0.0 only."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(IPv4Address("0.0.0.0"))]  # noqa: S104
            ),
            critical=False,
        )
        .add_extension(ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    cert_path, key_path = tmp / f"{name}.crt", tmp / f"{name}.key"
    cert_path.write_text(pem)
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return pem, cert_path, key_path


@dataclass
class TlsServer:
    port: int
    requests: list[bytes]


async def _serve(cert: Path, key: Path) -> tuple[asyncio.Server, TlsServer]:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    seen = TlsServer(0, [])

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            seen.requests.append(head)
            body = b'{"Version": "2.45.5"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, ssl.SSLError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
    seen.port = server.sockets[0].getsockname()[1]
    return server, seen


@pytest.fixture
async def tls(tmp_path: Path) -> AsyncIterator[tuple[str, str, TlsServer, Path]]:
    pem, cert, key = _self_signed(tmp_path, "portainer-a")
    server, seen = await _serve(cert, key)
    other_pem, _, _ = _self_signed(tmp_path, "portainer-b")
    try:
        yield pem, other_pem, seen, tmp_path
    finally:
        server.close()
        await server.wait_closed()


async def test_pinned_certificate_accepted_by_address_without_hostname_match(
    tls: tuple[str, str, TlsServer, Path],
) -> None:
    pem, _other, seen, _ = tls
    url = f"https://127.0.0.1:{seen.port}"
    async with PortainerClient(url, PORTAINER_KEY, pinned_cert_pem=pem) as c:
        assert await c.version() == "2.45.5"
    assert len(seen.requests) == 1
    # Without pinning the same certificate is refused (unknown issuer, wrong host name).
    async with PortainerClient(url, PORTAINER_KEY) as c:
        with pytest.raises(PortainerError) as err:
            await c.version()
    assert err.value.code == "certificate_untrusted"
    assert len(seen.requests) == 1


async def test_changed_certificate_refused_before_any_request(
    tls: tuple[str, str, TlsServer, Path],
) -> None:
    _pem, other_pem, seen, _ = tls
    url = f"https://127.0.0.1:{seen.port}"
    async with PortainerClient(url, PORTAINER_KEY, pinned_cert_pem=other_pem) as c:
        with pytest.raises(PortainerError) as err:
            await c.version()
    assert err.value.code == "certificate_changed"
    assert "certificate changed" in str(err.value)
    assert seen.requests == []  # the key was never sent


async def test_presented_certificate(tls: tuple[str, str, TlsServer, Path]) -> None:
    pem, _other, seen, _ = tls
    info = await presented_certificate(f"https://127.0.0.1:{seen.port}")
    assert info.pem.strip() == pem.strip()
    assert "localhost" in info.san and "0.0.0.0" in info.san  # noqa: S104
    assert len(info.sha256) == 64
    assert seen.requests == []


async def test_find_address_tries_https_first(tls: tuple[str, str, TlsServer, Path]) -> None:
    pem, _other, seen, _ = tls
    found = await find_address(f"127.0.0.1:{seen.port}")
    assert found.url == f"https://127.0.0.1:{seen.port}"
    # A certificate no public authority signed is shown for the administrator to compare.
    assert found.certificate is not None and found.certificate.pem.strip() == pem.strip()
    assert seen.requests == []


async def test_find_address_falls_back_to_http_and_sends_no_key() -> None:
    got: list[bytes] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        data = await reader.read(4096)
        got.append(data)
        if data.startswith(b"GET "):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        found = await find_address(f" 127.0.0.1:{port}/ ")
    assert (found.url, found.certificate) == (f"http://127.0.0.1:{port}", None)
    assert b"api-key" not in b"".join(got).lower()

    # Nothing listens there any more.
    with pytest.raises(PortainerError) as err:
        await find_address(f"127.0.0.1:{port}")
    assert err.value.code == "unreachable"


@pytest.mark.parametrize("address", ["", "user:pw@portainer.example.test", "ftp://x.example.test"])
async def test_find_address_refuses_what_is_no_address(address: str) -> None:
    with pytest.raises(PortainerError) as err:
        await find_address(address)
    assert err.value.code == "url_invalid"


# --- configuration backup ------------------------------------------------------------------------

ARCHIVE_PASSWORD = "p" * 43
WAIT = dt.timedelta(minutes=10)


async def test_download_backup_writes_the_archive_as_it_comes(tmp_path: Path) -> None:
    fake = FakePortainer.with_node()
    path = tmp_path / "archive"
    async with client(fake) as c:
        with path.open("wb") as to:
            size, digest = await c.download_backup(ARCHIVE_PASSWORD, to, limit=10**6, wait=WAIT)
    sent = fake.backup.archive
    assert path.read_bytes() == sent
    assert (size, digest) == (len(sent), hashlib.sha256(sent).hexdigest())
    archive.check(path, ARCHIVE_PASSWORD)


@pytest.mark.parametrize(
    ("mode", "code"),
    [("cut", "unreachable"), ("401", "key_refused"), ("408", "timeout"), ("500", "http_500")],
)
async def test_download_backup_failures(tmp_path: Path, mode: str, code: str) -> None:
    fake = FakePortainer.with_node()
    fake.backup.backup_modes = [mode]
    async with client(fake) as c:
        with (tmp_path / "archive").open("wb") as to, pytest.raises(PortainerError) as err:
            await c.download_backup(ARCHIVE_PASSWORD, to, limit=10**6, wait=WAIT)
    assert err.value.code == code
    assert ARCHIVE_PASSWORD not in str(err.value)


async def test_download_backup_stops_at_the_limit(tmp_path: Path) -> None:
    fake = FakePortainer.with_node()
    path = tmp_path / "archive"
    async with client(fake) as c:
        with path.open("wb") as to, pytest.raises(PortainerError) as err:
            await c.download_backup(ARCHIVE_PASSWORD, to, limit=100, wait=WAIT)
    assert err.value.code == "archive_too_large"
    assert path.stat().st_size <= 100


# --- reads during a backup (2.39 closes its database) --------------------------------------------


async def test_a_read_refused_during_a_backup_is_asked_again_after_it(tmp_path: Path) -> None:
    fake = FakePortainer.with_node("2.39.9")
    fake.closes_database = True
    gate = fake.backup.backup_gate = asyncio.Event()
    window = BackupWindow()

    async def backup() -> None:
        with window.open(), (tmp_path / "archive").open("wb") as to:
            async with client(fake) as c:
                await c.download_backup(ARCHIVE_PASSWORD, to, limit=10**6, wait=WAIT)

    running = asyncio.create_task(backup())
    while not fake.backup.backup_running:
        await asyncio.sleep(0)
    async with PortainerClient(URL, PORTAINER_KEY, transport=fake.transport(), backups=window) as c:
        read = asyncio.create_task(c.environments())
        while ("GET", "/api/endpoints") not in fake.requests:
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        assert not read.done()
        gate.set()
        assert len(await read) == 4
        await running
        # With no backup around, a refusal is a refusal at once.
        fake.key = "ptr_another"
        before = len(fake.requests)
        with pytest.raises(PortainerError) as err:
            await c.environments()
        assert err.value.code == "key_refused" and len(fake.requests) == before + 1


async def test_a_refusal_that_arrives_as_the_backup_ends_is_asked_again() -> None:
    """The overlap counts, not whether a backup runs when the answer arrives."""
    fake = FakePortainer.with_node("2.39.9")
    window = BackupWindow()
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            with window.open():  # began and ended while the read was on its way
                return httpx.Response(500, json={"message": "database not open"})
        answer: httpx.Response = fake.handle(request)
        return answer

    transport = httpx.MockTransport(handle)
    async with PortainerClient(URL, PORTAINER_KEY, transport=transport, backups=window) as c:
        assert len(await c.environments()) == 4
    assert calls == 2
