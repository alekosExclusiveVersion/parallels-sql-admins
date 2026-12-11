"""
common/mysql_client.py

Единая точка работы с MySQL.

Соединения обслуживает глобальный пул common/conn_pool.py: пары
(host, database) переиспользуют одно соединение между последовательными
запросами из любых потоков, а idle-кэш ограничен (pool_idle /
max_idle_connections / idle_timeout). Это исключает размножение
коннектов при параллельном батчинге, поиске размеров и мульти-запросах.

Ограничения (config.ini [mysql]):
  - max_connections     — потолок одновременно занятых соединений;
  - max_per_key         — максимум одновременных соединений к одной паре;
  - acquire_timeout     — ожидание свободного соединения в пуле.

Разорванные соединения пересоздаются, транзиентные ошибки
(2006/2013/1927/1053) повторяются один раз на свежем соединении.
"""

from __future__ import annotations

import atexit
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import pymysql
from pymysql.cursors import DictCursor
from pymysql.err import OperationalError

from common.config import config
from common.conn_pool import ConnectionPool
from common.logger import logger
from common.server_registry import SSHConfig, registry
from common.sql_builder import sql_builder
from common.ssh_tunnel import open_tunnel, ssh_tunnels

# Коды ошибок, означающих разрыв/невалидность соединения —
# после них запрос безопасно повторить на свежем соединении.
_RETRY_ERRNOS = {2006, 2013, 1927, 1053}


def _is_transient(ex: Exception) -> bool:
    if isinstance(ex, OperationalError) and ex.args:
        code = ex.args[0]
        if isinstance(code, int):
            return code in _RETRY_ERRNOS
    import zlib
    if isinstance(ex, zlib.error):
        return True
    return False


class MySQLClient:
    _UPDATE_TIMES_TTL = 300  # 5 минут кэш update_times
    _UPDATE_TIMES_STALE_DAYS = 7  # считаем update_time устаревшим через 7 дней
    _UNION_BATCH_SIZE = 50  # батчинг UNION ALL в database_update_times
    _KNOWN_TIMESTAMP_COLUMNS = (
        "ste_datetime", "refresh_date",
        "created_at", "updated_at",
        "date_added", "last_update",
        "date_created", "date_modified",
        "added_at", "modified_at",
        "inserted_at", "changed_at",
    )

    def __init__(self, cfg: Any = None) -> None:
        self.cfg = cfg or config.mysql
        self._query_hook = None
        self._hook_lock = threading.Lock()
        self._update_times_cache: dict[str, tuple[float, dict]] = {}
        self._pool = ConnectionPool(
            cfg=lambda: self.cfg,
            open_conn=lambda host, db: self._open_connection(host, db),
            alive_check=lambda conn: self._is_alive(conn),
            acquire_timeout=self.cfg.acquire_timeout,
            name="mysql",
        )
        atexit.register(self.close_all)

    def set_query_hook(self, hook) -> None:
        with self._hook_lock:
            self._query_hook = hook

    def _get_query_hook(self):
        with self._hook_lock:
            return self._query_hook

    # ----------------------------------------------------------
    # Пул соединений
    # ----------------------------------------------------------

    def _open_connection(self, host: str, database: str | None = None):
        """Открывает соединение с ретраями (без пула — «сырой» коннект)."""
        conn = None
        last_error = None

        user, password, real_host, port = registry.credentials_for(host)

        spec = registry.find(host)
        ssh = spec.ssh_config() if spec is not None else None
        tunnel_key = spec.host_key() if spec is not None else host

        for attempt in range(1, self.cfg.retry + 1):
            try:
                connect_host, connect_port = real_host, port
                if ssh is not None:
                    connect_host, connect_port = ssh_tunnels.endpoint_for(
                        tunnel_key,
                        ssh,
                        real_host,
                        port,
                        timeout=self.cfg.connect_timeout,
                    )

                conn = pymysql.connect(
                    host=connect_host,
                    port=connect_port,
                    user=user,
                    password=password,
                    database=database,
                    connect_timeout=self.cfg.connect_timeout,
                    read_timeout=self.cfg.read_timeout,
                    write_timeout=self.cfg.write_timeout,
                    cursorclass=DictCursor,
                    autocommit=True,
                    charset="utf8mb4",
                    compress=False,
                )
                break

            except Exception as ex:
                last_error = ex
                logger.warning(
                    f"{host}: попытка {attempt}/{self.cfg.retry} подключения "
                    f"не удалась ({ex})"
                )
                if attempt < self.cfg.retry:
                    import time
                    time.sleep(1)

        if conn is None:
            raise RuntimeError(
                f"Не удалось подключиться к {host}: {last_error}"
            )

        conn._psql_db = database
        # При SSH-туннеле pymysql видит 127.0.0.1; для логов/хуков
        # сохраняем реальный адрес сервера.
        try:
            conn.host = real_host
        except Exception:
            pass

        return conn

    def _discard_conn(self, conn) -> None:
        try:
            conn.close()
        except Exception:
            pass

    def _is_alive(self, conn) -> bool:
        try:
            conn.ping(reconnect=False)
            return True
        except Exception:
            return False

    def _pool_state(self) -> dict:
        """Снимок пула для тестов."""
        return self._pool.debug_state()

    @property
    def _idle_count(self) -> int:
        return self._pool.idle_count

    def _acquire(self, host: str, database: str | None = None):
        return self._pool.acquire(host, database)

    def _release(self, host: str, database: str | None = None, conn=None) -> None:
        if conn is not None:
            self._pool.release(host, database, conn)

    def close_all(self) -> None:
        """Закрывает все соединения пула и SSH-туннели (завершение)."""
        self._pool.close_all()
        ssh_tunnels.close_all()

    def close_host(self, host: str) -> int:
        """Сбрасывает соединения всех баз хоста (смена реквизитов).

        Вместе с соединениями закрывается и SSH-туннель хоста: после
        смены реквизитов он должен быть пересоздан с новыми параметрами.
        """
        affected = self._pool.close_host(host)
        ssh_tunnels.close_host(host)
        return affected

    @contextmanager
    def connect(self, host: str, database: str | None = None):
        conn = self._pool.acquire(host, database)

        try:
            yield conn
        finally:
            self._pool.release(host, database, conn)

    def execute_on_connection(
        self,
        conn,
        sql: str,
        params=None,
    ):

        hook = self._get_query_hook()

        if hook is not None:
            hook(
                sql,
                getattr(conn, "host", ""),
            )

        try:
            with conn.cursor() as cur:

                cur.execute(
                    sql,
                    params,
                )

                return cur.fetchall()

        except OperationalError as ex:
            if not _is_transient(ex):
                raise

            # Соединение разорвалось во время выполнения — повторяем
            # запрос один раз на свежем соединении.
            host = getattr(conn, "host", None)

            if not host:
                raise

            logger.warning(
                f"{host}: соединение разорвано ({ex}), повтор запроса"
            )

            new_conn = self._open_connection(
                host,
                getattr(conn, "_psql_db", None),
            )

            try:
                with new_conn.cursor() as cur:
                    cur.execute(sql, params)
                    return cur.fetchall()
            finally:
                self._discard_conn(new_conn)

    def list_databases_conn(
        self,
        conn,
    ):

        rows = self.execute_on_connection(
            conn,
            "SHOW DATABASES",
        )

        ignore = set(
            config.advanced.ignore_databases
        )

        prefix = config.filter.database_prefix
        pattern = config.filter.exclude_database_regex

        return [
            db
            for row in rows
            for db in row.values()
            if (
                db not in ignore
                and db.startswith(prefix)
                and not re.search(pattern, db)
            )
        ]

    def scan_settings_batch(
        self,
        conn,
        databases,
    ):

        rows = []

        for sql in sql_builder.build_scan_query(databases):
            rows.extend(
                self.execute_on_connection(
                    conn,
                    sql,
                )
            )

        return rows

    def get_settings_conn(
        self,
        conn,
        database,
    ):

        sql = f"""
    SELECT
        stg_name,
        stg_value
    FROM {sql_builder.quote_identifier(database)}.{sql_builder.quote_identifier(config.advanced.settings_table)}
    WHERE stg_name IN (%s,%s)
    """

        rows = self.execute_on_connection(
            conn,
            sql,
            (
                config.filter.country_setting,
                config.filter.target_setting,
            ),
        )

        return {
            r["stg_name"]: r["stg_value"]
            for r in rows
        }

    def query(self, host: str, sql: str, database: str | None = None,
              params: tuple[Any, ...] | None = None) -> list[dict]:
        with self.connect(host, database) as conn:
            return self.execute_on_connection(conn, sql, params)

    def list_databases(self, host: str) -> list[str]:
        """Список БД на сервере с учётом фильтров (prefix/regex/ignore)."""
        with self.connect(host) as conn:
            return self.list_databases_conn(conn)

    def list_all_databases(self, host: str) -> list[str]:
        """Все БД сервера (кроме системных из ignore_databases).

        Быстрый SHOW DATABASES — используется для мгновенного показа
        списка БД при раскрытии сервера (размеры подгружаются отдельно).
        """
        with self.connect(host) as conn:
            rows = self.execute_on_connection(conn, "SHOW DATABASES")

        ignore = set(config.advanced.ignore_databases)

        return sorted(
            db
            for row in rows
            for db in row.values()
            if db not in ignore
        )

    def edit_meta(self, host: str, database: str, table: str, conn=None):
        """(первичные ключи, все колонки) таблицы для редактирования ячеек.

        Если conn передан — переиспользует его (без второго acquire из пула).
        """
        own = conn is None
        if own:
            conn = self.connect(host, database).__enter__()
        try:
            pk = self.execute_on_connection(
                conn,
                "SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                "AND CONSTRAINT_NAME = 'PRIMARY' ORDER BY ORDINAL_POSITION",
                (database, table),
            )
            cols = self.execute_on_connection(
                conn,
                "SELECT COLUMN_NAME FROM information_schema.columns "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                "ORDER BY ORDINAL_POSITION",
                (database, table),
            )
        finally:
            if own:
                conn.__exit__(None, None, None)

        return (
            [row["COLUMN_NAME"] for row in pk],
            [row["COLUMN_NAME"] for row in cols],
        )

    def search_databases(
        self, host: str, mask: str
    ) -> list[dict[str, str]]:
        """Поиск БД по маске в стиле LIKE (например 'ar_%45').

        Возвращает list[dict] с ключами 'db' и 'site'.

        MySQL не поддерживает плейсхолдеры в `SHOW DATABASES LIKE`,
        поэтому маска экранируется через conn.escape() и подставляется
        вручную. Никаких дополнительных фильтров (prefix/regex/ignore)
        не применяется — маску задаёт пользователь явно.

        Домен (site) для найденных БД дозаполняется из таблицы настроек
        самой БД (cfg_settings.csSiteDomain) независимо от типа маски
        (и по имени БД, и по домену).

        Если маска похожа на домен (содержит точку):
        1) извлекает базовое имя (до первой точки) и ищет через SHOW DATABASES;
        2) дополнительно ищет БД по совпадению csSiteDomain с маской
           (среди БД, где есть таблица настроек).
        """
        mask = mask.strip()

        if not mask:
            return []

        with self.connect(host) as conn:
            escaped = conn.escape(mask)

            rows = self.execute_on_connection(
                conn,
                f"SHOW DATABASES LIKE {escaped}",
            )

            found: list[dict[str, str]] = [
                {"db": db, "site": ""}
                for row in rows
                for db in row.values()
            ]

            if "." in mask:
                # 1) Domain lookup via cfg_settings.csSiteDomain
                domain_dbs = self._search_databases_by_domain_conn(
                    conn, mask
                )
                found.extend(domain_dbs)

                # 2) Base name: activauto.ru → activauto
                base = mask.split(".")[0].lstrip("%").rstrip("_")
                if (
                    base
                    and len(base) >= 3
                    and "%" not in base
                    and "_" not in base
                    and "*" not in base
                    and "?" not in base
                ):
                    base_escaped = conn.escape(f"%{base}%")
                    base_rows = self.execute_on_connection(
                        conn,
                        f"SHOW DATABASES LIKE {base_escaped}",
                    )
                    for row in base_rows:
                        for db in row.values():
                            found.append({"db": db, "site": ""})

        # Дедупликация по db, первый site побеждает
        seen: set[str] = set()
        unique: list[dict[str, str]] = []
        for item in found:
            db = item["db"]
            if db and db not in seen:
                seen.add(db)
                unique.append(item)

        # Дозаполняем домен (site) для найденных БД из их же cfg_settings —
        # в т.ч. и для поиска по маске имени (без точки), где раньше
        # колонка «Сайт» оставалась пустой. Заполняются только те БД,
        # у которых site ещё пуст; при недоступности таблицы настроек
        # БД тихо пропускается.
        self._fill_sites_from_settings(conn, unique)
        return unique

    def database_update_times(
        self, host: str, databases: list[str]
    ) -> dict[str, str]:
        """Время последней активности БД для списка БД на сервере.

        Шаг 1: information_schema.tables — update_time (может быть stale для InnoDB).
        Шаг 2: information_schema.columns — ищем известные timestamp-колонки
                для БД где update_time = NULL или старше _UPDATE_TIMES_STALE_DAYS.
        Шаг 3: UNION ALL MAX(col) FROM db.table — батчами по 50.
        Итого: MAX(update_time, known_pattern) — берём самую свежую дату.

        Возвращает:
          {db: 'YYYY-MM-DD HH:MM:SS'} — реальная дата
          {db: ''}                     — нет данных
        Результат кэшируется 5 минут.
        """
        if not databases:
            return {}

        cache_key = f"{host}:{','.join(sorted(databases))}"
        now = time.time()
        cached = self._update_times_cache.get(cache_key)
        if cached and now - cached[0] < self._UPDATE_TIMES_TTL:
            return cached[1]

        try:
            placeholders = ", ".join(["%s"] * len(databases))

            # Шаг 1: update_time (может быть stale для InnoDB)
            sql1 = (
                "SELECT table_schema AS db, "
                "MAX(update_time) AS last_update, "
                "SUM(data_length + index_length) AS total_size "
                "FROM information_schema.tables "
                f"WHERE table_schema IN ({placeholders}) "
                "GROUP BY table_schema"
            )
            rows = self.query(host, sql1, params=tuple(databases))
            result: dict[str, str] = {}
            stale_dbs: list[str] = []
            cutoff = datetime.now() - timedelta(
                days=self._UPDATE_TIMES_STALE_DAYS
            )
            for row in rows:
                db = row.get("db")
                if not db:
                    continue
                ts = row.get("last_update")
                if ts:
                    result[db] = str(ts)
                    if isinstance(ts, datetime) and ts < cutoff:
                        stale_dbs.append(db)
                else:
                    stale_dbs.append(db)

            # Шаг 2+3: known-pattern для БД с NULL или stale update_time
            if stale_dbs:
                stale_placeholders = ", ".join(
                    ["%s"] * len(stale_dbs)
                )
                col_names = ", ".join(
                    ["%s"] * len(self._KNOWN_TIMESTAMP_COLUMNS)
                )
                sql2 = (
                    "SELECT table_schema AS db, "
                    "table_name AS tbl, "
                    "column_name AS col "
                    "FROM information_schema.columns "
                    f"WHERE table_schema IN ({stale_placeholders}) "
                    f"AND column_name IN ({col_names})"
                )
                try:
                    cols = self.query(
                        host, sql2,
                        params=tuple(stale_dbs)
                        + tuple(self._KNOWN_TIMESTAMP_COLUMNS),
                    )
                    if cols:
                        union_parts = []
                        for c in cols:
                            db = c.get("db", "")
                            tbl = c.get("tbl", "")
                            col = c.get("col", "")
                            if db and tbl and col:
                                union_parts.append(
                                    f"SELECT '{db}' AS db, "
                                    f"MAX(`{col}`) AS act "
                                    f"FROM `{db}`.`{tbl}`"
                                )
                        # Батчинг: по 50 подзапросов
                        for i in range(
                            0, len(union_parts), self._UNION_BATCH_SIZE
                        ):
                            batch = union_parts[
                                i : i + self._UNION_BATCH_SIZE
                            ]
                            try:
                                sql3 = " UNION ALL ".join(batch)
                                stat_rows = self.query(host, sql3)
                                for row in stat_rows:
                                    db = row.get("db")
                                    act = row.get("act")
                                    if db and act:
                                        act_str = str(act)
                                        if (
                                            db not in result
                                            or act_str > result[db]
                                        ):
                                            result[db] = act_str
                            except Exception as ex:
                                logger.warning(
                                    f"{host}: UNION ALL batch "
                                    f"failed ({ex})"
                                )
                except Exception as ex:
                    logger.warning(
                        f"{host}: known-pattern fallback "
                        f"failed ({ex})"
                    )

            ts_count = sum(1 for v in result.values() if v)
            logger.info(
                f"{host}: update_times — "
                f"{len(result)} db(s), "
                f"{ts_count} with timestamp"
            )
            self._update_times_cache[cache_key] = (now, result)
            return result
        except Exception as ex:
            logger.warning(
                f"{host}: database_update_times failed ({ex})"
            )
            return {}

    def _search_databases_by_domain_conn(
        self,
        conn,
        mask: str,
    ) -> list[dict[str, str]]:
        """Ищет БД по домену/адресу сайта через cfg_settings.csSiteDomain.

        Возвращает list[dict] с ключами 'db' и 'site'.
        Выполняется на переданном соединении: перечисляет БД сервера
        (с учётом фильтров prefix/regex/ignore), оставляет те, где есть
        таблица настроек, и одним UNION ALL по пакетам (50 БД) сравнивает
        csSiteDomain с маской. При недоступности БД таблица настроек
        недоступна для чтения — БД пропускается.
        """
        pattern = mask

        if "%" not in pattern:
            pattern = f"%{pattern}%"

        escaped = conn.escape(pattern)

        settings_table = config.advanced.settings_table
        site_setting = config.filter.site_setting

        try:
            databases = self.list_databases_conn(conn)
            with_settings = self.filter_databases_with_settings_conn(
                conn, databases
            )
        except Exception as ex:
            logger.warning(
                f"{getattr(conn, 'host', '?')}: поиск по домену "
                f"недоступен — {ex}"
            )
            return []

        site_map: dict[str, str] = {}

        try:
            for chunk in sql_builder.chunk(with_settings, 50):
                selects: list[str] = []
                for db in chunk:
                    selects.append(
                        f"SELECT {conn.escape(db)} AS db_name, stg_value "
                        f"FROM {sql_builder.quote_identifier(db)}."
                        f"{sql_builder.quote_identifier(settings_table)} "
                        f"WHERE stg_name = {conn.escape(site_setting)} "
                        f"AND stg_value LIKE {escaped} LIMIT 1"
                    )
                rows = self.execute_on_connection(
                    conn,
                    " UNION ALL ".join(selects),
                )
                for row in rows:
                    name = row["db_name"]
                    if name and name not in site_map:
                        site_map[name] = row.get("stg_value", "")
        except Exception as ex:
            logger.warning(
                f"{getattr(conn, 'host', '?')}: поиск по домену "
                f"недоступен (cfg_settings) — {ex}"
            )
            return []

        return [
            {"db": db, "site": site}
            for db, site in site_map.items()
            if site
        ]

    def _fill_sites_from_settings(
        self,
        conn,
        items: list[dict[str, str]],
    ) -> None:
        """Дозаполняет домен (site) для найденных БД из cfg_settings.

        Для каждой БД из items, у которой site ещё пуст, читает настройку
        сайта (csSiteDomain по умолчанию) из таблицы настроек самой БД.
        Выполняется на переданном соединении: один запрос для списка БД
        (пакетами по 200), затем для каждой БД с пустым сайтом — точечный
        запрос в её cfg_settings. При недоступности БД/таблицы тихо
        пропускается (site остаётся пустым). Модифицирует items на месте.
        """
        missing = [item["db"] for item in items if not item.get("site")]
        if not missing:
            return

        host = getattr(conn, "host", "?")
        settings_table = config.advanced.settings_table
        site_setting = config.filter.site_setting

        site_map: dict[str, str] = {}
        matched = 0

        try:
            with_settings = self.filter_databases_with_settings_conn(
                conn, missing
            )

            for db in with_settings:
                try:
                    rows = self.execute_on_connection(
                        conn,
                        f"SELECT stg_value FROM "
                        f"{sql_builder.quote_identifier(db)}."
                        f"{sql_builder.quote_identifier(settings_table)} "
                        "WHERE stg_name = %s LIMIT 1",
                        (site_setting,),
                    )
                except Exception as ex:
                    logger.warning(
                        f"{host}: чтение настроек для {db} недоступно "
                        f"({ex})"
                    )
                    continue

                value = rows[0].get("stg_value", "") if rows else ""
                if value:
                    site_map[db] = value
                    matched += 1
        except Exception as ex:
            logger.warning(
                f"{host}: заполнение домена недоступно — {ex}; "
                f"домен будет пустым для {len(missing)} БД(ы)"
            )
            return

        filled = sum(1 for it in items if not it.get("site")
                     and site_map.get(it["db"]))
        logger.info(
            f"{host}: домен дозаполнен для {filled} из {len(missing)} "
            f"БД(ы) из cfg_settings.{site_setting} "
            f"(значений {matched})"
        )

        for item in items:
            if not item.get("site"):
                item["site"] = site_map.get(item["db"], "")

    def has_cfg_settings_conn(self, conn, database: str) -> bool:
        rows = self.execute_on_connection(
            conn,
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = %s AND table_name = %s LIMIT 1",
            (database, config.advanced.settings_table),
        )
        return bool(rows)

    def filter_databases_with_settings_conn(
        self,
        conn,
        databases: list[str],
    ) -> list[str]:
        """Оставляет БД, в которых есть таблица настроек.

        Один запрос на чанк (вместо отдельного запроса на каждую БД),
        что резко сокращает число обращений к серверу для больших списков.
        """
        if not databases:
            return []

        settings_table = config.advanced.settings_table
        found = set()

        for chunk in sql_builder.chunk(list(databases), 200):
            placeholders = ", ".join(["%s"] * len(chunk))

            rows = self.execute_on_connection(
                conn,
                "SELECT DISTINCT table_schema "
                "FROM information_schema.tables "
                "WHERE table_name = %s "
                f"AND table_schema IN ({placeholders})",
                (settings_table, *chunk),
            )

            found.update(
                row["table_schema"]
                for row in rows
            )

        return [db for db in databases if db in found]

    def has_cfg_settings(self, host: str, database: str) -> bool:
        with self.connect(host, database) as conn:
            return self.has_cfg_settings_conn(conn, database)

    def get_settings(self, host: str, database: str) -> dict[str, str]:
        """Возвращает country/target настройки БД по открытому соединению."""
        with self.connect(host, database) as conn:
            return self.get_settings_conn(conn, database)

    # ----------------------------------------------------------
    # Размеры БД и таблиц
    # ----------------------------------------------------------

    def kill_connection(self, host: str, connection_id: int) -> None:
        """Прерывает запрос на сервере через KILL (отдельным соединением)."""
        with self.connect(host) as conn:
            with conn.cursor() as cur:
                cur.execute(f"KILL {int(connection_id)}")

    def connection_id(self, conn) -> int | None:
        """Идентификатор соединения для прерывания активного запроса."""
        try:
            return conn.thread_id()
        except Exception:
            return None

    def _connect_direct(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
    ):
        return pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            connect_timeout=self.cfg.connect_timeout,
            cursorclass=DictCursor,
            autocommit=True,
            charset="utf8mb4",
        )

    @contextmanager
    def _direct_connection(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        ssh: SSHConfig | None = None,
    ):
        """Прямое соединение (для проверки) с опциональным SSH-туннелем."""
        if ssh is None:
            conn = self._connect_direct(host, port, user, password)
            try:
                yield conn
            finally:
                conn.close()
            return

        with open_tunnel(
            ssh, host, port, timeout=self.cfg.connect_timeout
        ) as (local_host, local_port):
            conn = self._connect_direct(
                local_host, local_port, user, password
            )
            try:
                yield conn
            finally:
                conn.close()

    def test_connection(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        ssh: SSHConfig | None = None,
    ) -> tuple[bool, str]:
        """Проверка подключения с явными реквизитами (для диалога сервера)."""
        try:
            with self._direct_connection(
                host, port, user, password, ssh
            ):
                pass
        except Exception as ex:
            return False, str(ex)

        return True, ""

    def server_info(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        ssh: SSHConfig | None = None,
    ) -> str:
        """Версия сервера MySQL (SELECT VERSION())."""
        try:
            with self._direct_connection(
                host, port, user, password, ssh
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT VERSION() AS v")
                    row = cur.fetchone()
            return row["v"] if row else ""
        except Exception:
            return ""

    def server_catalog(
        self,
        host: str,
    ) -> tuple[dict[str, int], dict[str, list[tuple[str, int]]]]:
        """Размеры всех БД и полный список таблиц сервера одним запросом.

        Возвращает (sizes, tables):
          sizes — {db: суммарный размер в байтах};
          tables — {db: [(table_name, размер в байтах)]} по убыванию размера.

        Используется при раскрытии сервера, чтобы показывать таблицы
        мгновенно (без отдельного запроса на каждую БД).
        """
        sql = """
SELECT
    table_schema AS db,
    table_name AS table_name,
    (data_length + index_length) AS total
FROM information_schema.tables
WHERE table_schema NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')
ORDER BY table_schema, total DESC
"""
        rows = self.query(host, sql)

        sizes: dict[str, int] = {}
        tables: dict[str, list[tuple[str, int]]] = {}

        for row in rows:
            db = row.get("db")
            if not db:
                continue

            size = int(row.get("total") or 0)
            sizes[db] = sizes.get(db, 0) + size

            table_name = row.get("table_name")
            if table_name:
                tables.setdefault(db, []).append((table_name, size))

        return sizes, tables

    def database_sizes(self, host: str) -> dict[str, int]:
        """Суммарный размер (в байтах) по каждой БД на сервере.

        Запрос читает статистику information_schema и не требует
        полного доступа к данным.
        """
        sql = """
SELECT
    table_schema AS db,
    SUM(data_length + index_length) AS total
FROM information_schema.tables
WHERE table_schema NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')
GROUP BY table_schema
ORDER BY table_schema
"""
        rows = self.query(host, sql)

        return {
            row["db"]: int(row["total"] or 0)
            for row in rows
            if row.get("db")
        }

    def database_table_sizes(
        self,
        host: str,
        database: str,
    ) -> list[tuple[str, int]]:
        """Список (таблица, размер в байтах) для одной БД.

        Соединение открывается без default-схемы (ключ пула (host, None)),
        поэтому последовательные вызовы для разных БД сервера
        переиспользуют одно и то же соединение.
        """
        sql = f"""
SELECT
    table_name AS table_name,
    (data_length + index_length) AS total
FROM information_schema.tables
WHERE table_schema = %s
ORDER BY total DESC
"""
        rows = self.query(host, sql, None, (database,))

        return [
            (row["table_name"], int(row["total"] or 0))
            for row in rows
            if row.get("table_name")
        ]


mysql = MySQLClient()


if __name__ == "__main__":
    print("MySQL client loaded.")
