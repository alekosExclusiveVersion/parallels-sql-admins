"""
tests/test_ssh_tunnel.py

Тесты SSH-туннеля:
- SSH-параметры в ServerSpec и их шифрованное хранение в servers.json;
- переиспользование/пересоздание туннелей TunnelManager;
- реальная пересылка данных через локальный порт (paramiko подменён);
- подключение MySQL-клиента к локальному endpoint туннеля.
"""

import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from common.server_registry import (
    ENGINE_MSSQL,
    ENGINE_MYSQL,
    SSHConfig,
    ServerRegistry,
    ServerSpec,
)
from common.ssh_tunnel import SSHTunnel, TunnelManager


class _StubVault:
    """Разблокированный vault: шифрование помечается префиксом enc:."""

    unlocked = True
    meta = {"version": 1, "kind": "file_key"}

    def encrypt(self, value: str) -> str:
        return f"enc:{value}" if value else ""

    def decrypt(self, value: str) -> str:
        return value[4:] if value.startswith("enc:") else value


def _make_registry(tmp: Path) -> ServerRegistry:
    reg = ServerRegistry()
    reg.servers_file = tmp / "servers.json"
    reg.key_file = tmp / "servers.key"
    reg.backups_dir = tmp / "backups"
    reg.vault = _StubVault()
    reg._reference_file = lambda: tmp / "reference.json"
    (tmp / "reference.json").write_text("[]", encoding="utf-8")
    return reg


class TestSSHConfig(unittest.TestCase):

    def test_defaults_to_port_22(self):
        ssh = SSHConfig(host="jump.example.com", user="u", password="p")
        self.assertEqual(ssh.port, 22)

    def test_spec_returns_config_only_for_mysql(self):
        spec = ServerSpec(
            host="db", engine=ENGINE_MYSQL,
            ssh_host="jump", ssh_port=2222,
            ssh_user="u", ssh_password="p",
        )
        self.assertEqual(
            spec.ssh_config(),
            SSHConfig(host="jump", port=2222, user="u", password="p"),
        )

        spec.engine = ENGINE_MSSQL
        self.assertIsNone(spec.ssh_config())

    def test_no_ssh_host_means_disabled(self):
        self.assertIsNone(ServerSpec(host="db").ssh_config())


class TestSSHPersistence(unittest.TestCase):

    def test_ssh_password_is_encrypted_and_loaded(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = _make_registry(tmp)
            reg.save([
                ServerSpec(
                    host="db.example.com",
                    port=3306,
                    engine=ENGINE_MYSQL,
                    user="sqluser",
                    password="sqlpw",
                    ssh_host="jump.example.com",
                    ssh_port=2222,
                    ssh_user="sshuser",
                    ssh_password="sshpw",
                )
            ])

            raw = json.loads(
                reg.servers_file.read_text(encoding="utf-8")
            )
            entry = raw["servers"][0]
            self.assertEqual(entry["ssh_host"], "jump.example.com")
            self.assertEqual(entry["ssh_port"], 2222)
            self.assertEqual(entry["ssh_user"], "sshuser")
            self.assertEqual(entry["ssh_password"], "enc:sshpw")
            self.assertNotEqual(entry["ssh_password"], "sshpw")

            loaded = _make_registry(tmp).load()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].ssh_password, "sshpw")
            self.assertEqual(
                loaded[0].ssh_config(),
                SSHConfig(
                    host="jump.example.com",
                    port=2222,
                    user="sshuser",
                    password="sshpw",
                ),
            )


class _FakeTunnel:
    instances: list["_FakeTunnel"] = []

    def __init__(self, ssh, remote_host, remote_port, timeout=10.0):
        self.ssh = ssh
        self.remote = (remote_host, remote_port)
        self.alive = True
        self.closed = False
        self.local_port = 10000 + len(_FakeTunnel.instances)
        _FakeTunnel.instances.append(self)

    def start(self):
        return self.local_port

    def is_alive(self):
        return self.alive and not self.closed

    def matches(self, ssh, remote_host, remote_port):
        return self.ssh == ssh and self.remote == (remote_host, remote_port)

    def close(self):
        self.closed = True


class TestTunnelManager(unittest.TestCase):

    def setUp(self):
        _FakeTunnel.instances = []
        self.manager = TunnelManager()
        self.ssh = SSHConfig(host="jump", user="u", password="p")

    def test_reuses_tunnel_for_same_server(self):
        with patch("common.ssh_tunnel.SSHTunnel", _FakeTunnel):
            first = self.manager.endpoint_for("db:3306", self.ssh, "db", 3306)
            second = self.manager.endpoint_for("db:3306", self.ssh, "db", 3306)

        self.assertEqual(first, second)
        self.assertEqual(len(_FakeTunnel.instances), 1)

    def test_recreates_tunnel_on_changed_ssh_config(self):
        with patch("common.ssh_tunnel.SSHTunnel", _FakeTunnel):
            first = self.manager.endpoint_for("db:3306", self.ssh, "db", 3306)
            changed = SSHConfig(host="jump", user="u", password="new")
            second = self.manager.endpoint_for("db:3306", changed, "db", 3306)

        self.assertNotEqual(first, second)
        self.assertEqual(len(_FakeTunnel.instances), 2)
        self.assertTrue(_FakeTunnel.instances[0].closed)

    def test_close_host_closes_tunnel(self):
        with patch("common.ssh_tunnel.SSHTunnel", _FakeTunnel):
            self.manager.endpoint_for("db:3306", self.ssh, "db", 3306)
            self.assertEqual(self.manager.close_host("db"), 1)

        self.assertTrue(_FakeTunnel.instances[0].closed)


class _FakeChannel:
    def __init__(self, sock):
        self.sock = sock

    def recv(self, size):
        return self.sock.recv(size)

    def sendall(self, data):
        self.sock.sendall(data)

    def shutdown_write(self):
        try:
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self):
        self.sock.close()


class _FakeTransport:
    def __init__(self):
        self.active = True
        self.channels = []

    def is_active(self):
        return self.active

    def open_channel(self, kind, dest, src, timeout=None):
        local, remote = socket.socketpair()
        self.channels.append(_FakeChannel(remote))
        return _FakeChannel(local)

    def set_keepalive(self, seconds):
        pass

    def close(self):
        self.active = False


class _FakeSSHClient:
    last = None

    def __init__(self):
        self.transport = _FakeTransport()
        _FakeSSHClient.last = self

    def load_system_host_keys(self):
        pass

    def set_missing_host_key_policy(self, policy):
        pass

    def connect(self, **kwargs):
        self.kwargs = kwargs

    def get_transport(self):
        return self.transport

    def close(self):
        pass


def _recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            break
        data += chunk
    return data


class TestTunnelRelay(unittest.TestCase):

    def test_data_is_forwarded_through_local_port(self):
        with patch("paramiko.SSHClient", _FakeSSHClient):
            tunnel = SSHTunnel(
                SSHConfig(host="jump", user="u", password="p"),
                "db.internal",
                3306,
                timeout=2,
            )
            port = tunnel.start()
            client = socket.create_connection(
                ("127.0.0.1", port), timeout=5
            )
            try:
                deadline = time.monotonic() + 5
                while (
                    not _FakeSSHClient.last.transport.channels
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)

                remote = _FakeSSHClient.last.transport.channels[0]

                client.sendall(b"hello")
                self.assertEqual(_recv_exact(remote.sock, 5), b"hello")

                remote.sendall(b"world")
                self.assertEqual(_recv_exact(client, 5), b"world")
            finally:
                client.close()
                tunnel.close()


class TestMySQLTunnel(unittest.TestCase):

    def _client(self):
        from common.mysql_client import MySQLClient

        return MySQLClient()

    def test_open_connection_uses_tunnel_endpoint(self):
        from common.server_registry import registry

        spec = ServerSpec(
            host="db.example.com", port=3306, engine=ENGINE_MYSQL,
            ssh_host="jump", ssh_user="u", ssh_password="p",
        )
        client = self._client()

        with (
            patch.object(registry, "find", return_value=spec),
            patch.object(
                registry, "credentials_for",
                return_value=("sql", "pw", "db.example.com", 3306),
            ),
            patch(
                "common.mysql_client.ssh_tunnels.endpoint_for",
                return_value=("127.0.0.1", 45678),
            ) as endpoint,
            patch(
                "common.mysql_client.pymysql.connect",
                return_value=MagicMock(),
            ) as connect,
        ):
            conn = client._open_connection("db.example.com:3306")

        endpoint.assert_called_once()
        self.assertEqual(endpoint.call_args.args[0], "db.example.com:3306")
        self.assertEqual(connect.call_args.kwargs["host"], "127.0.0.1")
        self.assertEqual(connect.call_args.kwargs["port"], 45678)
        self.assertEqual(conn.host, "db.example.com")

    def test_open_connection_without_ssh_uses_real_host(self):
        from common.server_registry import registry

        spec = ServerSpec(host="db.example.com", port=3306, engine=ENGINE_MYSQL)
        client = self._client()

        with (
            patch.object(registry, "find", return_value=spec),
            patch.object(
                registry, "credentials_for",
                return_value=("sql", "pw", "db.example.com", 3306),
            ),
            patch(
                "common.mysql_client.ssh_tunnels.endpoint_for"
            ) as endpoint,
            patch(
                "common.mysql_client.pymysql.connect",
                return_value=MagicMock(),
            ) as connect,
        ):
            client._open_connection("db.example.com:3306")

        endpoint.assert_not_called()
        self.assertEqual(connect.call_args.kwargs["host"], "db.example.com")
        self.assertEqual(connect.call_args.kwargs["port"], 3306)

    def test_test_connection_uses_temporary_tunnel(self):
        client = self._client()
        ssh = SSHConfig(host="jump", user="u", password="p")

        @contextmanager
        def fake_tunnel(ssh_cfg, remote_host, remote_port, timeout=10.0):
            self.assertEqual(ssh_cfg, ssh)
            self.assertEqual((remote_host, remote_port), ("db", 3306))
            yield "127.0.0.1", 12345

        with (
            patch("common.mysql_client.open_tunnel", fake_tunnel),
            patch.object(
                client, "_connect_direct",
                return_value=MagicMock(),
            ) as connect,
        ):
            ok, message = client.test_connection(
                "db", 3306, "sql", "pw", ssh=ssh
            )

        self.assertTrue(ok, message)
        connect.assert_called_once_with("127.0.0.1", 12345, "sql", "pw")


if __name__ == "__main__":
    unittest.main()
