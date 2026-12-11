"""
common/ssh_tunnel.py

SSH-туннель до сервера БД (только MySQL).

Туннель поднимает локальный TCP-порт на 127.0.0.1 и перенаправляет
соединения на удалённый хост/порт через SSH-канал paramiko
(direct-tcpip). Клиент MySQL подключается к локальному порту, а трафик
идёт через SSH-сервер.

TunnelManager кэширует туннели по ключу сервера (host:port): все
соединения пула к одному серверу делят один туннель. При смене
SSH-параметров или смерти транспорта туннель пересоздаётся;
close_host/close_all закрывают его вместе с пулом.

Аутентификация — только по паролю (allow_agent/look_for_keys выключены).
Неизвестный host key принимается с предупреждением (WarningPolicy):
системный known_hosts загружается, но первый коннект к хосту не
блокируется.
"""

from __future__ import annotations

import socket
import threading
from contextlib import contextmanager
from typing import Iterator

from common.logger import logger
from common.server_registry import SSHConfig

_BUFSIZE = 65536
_ACCEPT_TIMEOUT = 0.5
_KEEPALIVE = 30


class SSHTunnelError(RuntimeError):
    """Ошибка установки/работы SSH-туннеля."""


class SSHTunnel:
    """Один SSH-туннель localhost:port → remote_host:remote_port."""

    def __init__(
        self,
        ssh: SSHConfig,
        remote_host: str,
        remote_port: int,
        timeout: float = 10.0,
    ) -> None:
        self._ssh = ssh
        self._remote = (remote_host, int(remote_port))
        self._timeout = float(timeout or 10.0)

        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._server: socket.socket | None = None
        self._client = None
        self._transport = None
        self._channels: set = set()
        self._local_port = 0

    @property
    def local_port(self) -> int:
        return self._local_port

    @property
    def remote(self) -> tuple[str, int]:
        return self._remote

    def matches(
        self,
        ssh: SSHConfig,
        remote_host: str,
        remote_port: int,
    ) -> bool:
        return self._ssh == ssh and self._remote == (remote_host, int(remote_port))

    def is_alive(self) -> bool:
        transport = self._transport
        return (
            not self._closed.is_set()
            and transport is not None
            and transport.is_active()
        )

    # ----------------------------------------------------------
    # Запуск / остановка
    # ----------------------------------------------------------

    def start(self) -> int:
        """Открывает SSH-соединение и локальный порт. Возвращает порт."""
        if self._server is not None:
            return self._local_port

        try:
            import paramiko
        except ImportError as ex:
            raise SSHTunnelError(
                "Для SSH-туннеля требуется пакет paramiko"
            ) from ex

        client = paramiko.SSHClient()
        client.load_system_host_keys()
        client.set_missing_host_key_policy(paramiko.WarningPolicy())

        try:
            client.connect(
                hostname=self._ssh.host,
                port=self._ssh.port,
                username=self._ssh.user,
                password=self._ssh.password,
                timeout=self._timeout,
                banner_timeout=self._timeout,
                auth_timeout=self._timeout,
                allow_agent=False,
                look_for_keys=False,
            )
        except Exception as ex:
            try:
                client.close()
            except Exception:
                pass
            raise SSHTunnelError(
                f"SSH-подключение к {self._ssh.endpoint()} не удалось: {ex}"
            ) from ex

        transport = client.get_transport()
        if transport is None or not transport.is_active():
            try:
                client.close()
            except Exception:
                pass
            raise SSHTunnelError(
                f"SSH-соединение с {self._ssh.endpoint()} не активно"
            )
        transport.set_keepalive(_KEEPALIVE)

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("127.0.0.1", 0))
            server.listen(16)
            server.settimeout(_ACCEPT_TIMEOUT)
        except OSError:
            server.close()
            transport.close()
            client.close()
            raise

        self._client = client
        self._transport = transport
        self._server = server
        self._local_port = server.getsockname()[1]

        thread = threading.Thread(
            target=self._accept_loop,
            name=f"ssh-tunnel-{self._ssh.host}:{self._local_port}",
            daemon=True,
        )
        thread.start()

        logger.info(
            f"SSH-туннель {self._ssh.endpoint()} → "
            f"{self._remote[0]}:{self._remote[1]} открыт на "
            f"127.0.0.1:{self._local_port}"
        )
        return self._local_port

    def close(self) -> None:
        with self._lock:
            self._closed.set()
            server, self._server = self._server, None
            channels = list(self._channels)
            self._channels.clear()
            transport, self._transport = self._transport, None
            client, self._client = self._client, None

        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        for chan in channels:
            try:
                chan.close()
            except Exception:
                pass
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ----------------------------------------------------------
    # Пересылка
    # ----------------------------------------------------------

    def _accept_loop(self) -> None:
        server = self._server
        while not self._closed.is_set() and server is not None:
            try:
                conn, _ = server.accept()
            except socket.timeout:
                if not self.is_alive():
                    break
                continue
            except OSError:
                break

            threading.Thread(
                target=self._handle_client,
                args=(conn,),
                daemon=True,
            ).start()

    def _handle_client(self, conn: socket.socket) -> None:
        chan = None
        try:
            transport = self._transport
            if transport is None or not transport.is_active():
                return
            chan = transport.open_channel(
                "direct-tcpip",
                self._remote,
                conn.getpeername(),
                timeout=self._timeout,
            )
            if chan is None:
                raise SSHTunnelError("SSH-сервер отклонил открытие канала")

            with self._lock:
                self._channels.add(chan)

            pump = threading.Thread(
                target=self._pump,
                args=(conn, chan, True),
                daemon=True,
            )
            pump.start()
            self._pump(chan, conn, False)
            pump.join(timeout=1.0)
        except Exception as ex:
            logger.warning(
                f"SSH-туннель {self._ssh.endpoint()}: канал не открыт ({ex})"
            )
        finally:
            if chan is not None:
                with self._lock:
                    self._channels.discard(chan)
                try:
                    chan.close()
                except Exception:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def _pump(self, src, dst, dst_is_channel: bool) -> None:
        try:
            while not self._closed.is_set():
                data = src.recv(_BUFSIZE)
                if not data:
                    break
                dst.sendall(data)
        except (OSError, EOFError):
            pass
        finally:
            try:
                if dst_is_channel:
                    dst.shutdown_write()
                else:
                    dst.shutdown(socket.SHUT_WR)
            except Exception:
                pass


class TunnelManager:
    """Кэш SSH-туннелей по ключу сервера (host:port)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tunnels: dict[str, SSHTunnel] = {}

    def endpoint_for(
        self,
        key: str,
        ssh: SSHConfig,
        remote_host: str,
        remote_port: int,
        timeout: float = 10.0,
    ) -> tuple[str, int]:
        """Локальный (host, port) туннеля для сервера.

        Переиспользует живой туннель с теми же параметрами, иначе
        пересоздаёт его.
        """
        with self._lock:
            tunnel = self._tunnels.get(key)
            if (
                tunnel is not None
                and tunnel.is_alive()
                and tunnel.matches(ssh, remote_host, remote_port)
            ):
                return "127.0.0.1", tunnel.local_port
            if tunnel is not None:
                self._tunnels.pop(key, None)

        if tunnel is not None:
            tunnel.close()

        fresh = SSHTunnel(ssh, remote_host, remote_port, timeout=timeout)
        fresh.start()

        with self._lock:
            existing = self._tunnels.get(key)
            if (
                existing is not None
                and existing.is_alive()
                and existing.matches(ssh, remote_host, remote_port)
            ):
                fresh.close()
                return "127.0.0.1", existing.local_port
            if existing is not None:
                existing.close()
            self._tunnels[key] = fresh
            return "127.0.0.1", fresh.local_port

    def close_host(self, host_key: str) -> int:
        base = str(host_key).rsplit(":", 1)[0]
        with self._lock:
            keys = [
                key
                for key in self._tunnels
                if key == host_key or str(key).rsplit(":", 1)[0] == base
            ]
            tunnels = [self._tunnels.pop(key) for key in keys]
        for tunnel in tunnels:
            tunnel.close()
        return len(tunnels)

    def close_all(self) -> None:
        with self._lock:
            tunnels = list(self._tunnels.values())
            self._tunnels.clear()
        for tunnel in tunnels:
            tunnel.close()


@contextmanager
def open_tunnel(
    ssh: SSHConfig,
    remote_host: str,
    remote_port: int,
    timeout: float = 10.0,
) -> Iterator[tuple[str, int]]:
    """Временный туннель (проверка соединения из диалога сервера)."""
    tunnel = SSHTunnel(ssh, remote_host, remote_port, timeout=timeout)
    port = tunnel.start()
    try:
        yield "127.0.0.1", port
    finally:
        tunnel.close()


ssh_tunnels = TunnelManager()
