"""SQLite-compatible access to the hosted Turso database."""

import sqlite3

import libsql


class Row(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    @property
    def lastrowid(self):
        return self.cursor.lastrowid

    def _row(self, values):
        return Row(zip((column[0] for column in self.cursor.description), values))

    def fetchone(self):
        values = self.cursor.fetchone()
        return None if values is None else self._row(values)

    def fetchall(self):
        return [self._row(values) for values in self.cursor.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class CloudDatabase:
    def __init__(self, url: str, token: str):
        self.connection = libsql.connect(database=url, auth_token=token, timeout=15)

    def execute(self, sql, parameters=()):
        try:
            return Cursor(self.connection.execute(sql, parameters))
        except ValueError as error:
            if "constraint failed" in str(error).lower():
                raise sqlite3.IntegrityError(str(error)) from error
            raise

    def executemany(self, sql, parameters):
        return Cursor(self.connection.executemany(sql, list(parameters)))

    def executescript(self, script):
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self.execute(statement)
                statement = ""

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
