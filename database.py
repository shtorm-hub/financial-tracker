import os
import json
import hashlib
import time
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

DEFAULT_DATABASE = Path(__file__).resolve().parent / 'financial.db'
SCHEMA_VERSION = 4


def database_path(path=None):
    return str(Path(path or os.environ.get('FINANCIAL_DATABASE', DEFAULT_DATABASE)).expanduser().resolve())


def connect(path, readonly=False, create=False):
    target = Path(database_path(path))
    if create:
        connection = sqlite3.connect(target)
    else:
        mode = 'ro' if readonly else 'rw'
        connection = sqlite3.connect(target.as_uri() + '?mode=' + mode, uri=True)
    connection.execute('PRAGMA foreign_keys = ON')
    return connection


def _schema_tokens(sql):
    """Tokenize the small SQLite DDL subset needed to locate CHECK clauses.

    This is deliberately not a SQL parser.  It recognises comments, quoted
    identifiers and string literals so text inside them cannot be mistaken for
    a constraint.  Callers only compare complete, known predicate token lists.
    """
    if not isinstance(sql, str):
        raise ValueError('missing table DDL')
    tokens, index, size = [], 0, len(sql)
    while index < size:
        character = sql[index]
        if character.isspace():
            index += 1
        elif sql.startswith('--', index):
            newline = sql.find('\n', index + 2)
            index = size if newline == -1 else newline + 1
        elif sql.startswith('/*', index):
            end = sql.find('*/', index + 2)
            if end == -1:
                raise ValueError('unterminated SQL comment')
            index = end + 2
        elif character == "'":
            index += 1
            value = []
            while index < size:
                if sql[index] == "'":
                    if index + 1 < size and sql[index + 1] == "'":
                        value.append("'")
                        index += 2
                    else:
                        index += 1
                        break
                else:
                    value.append(sql[index])
                    index += 1
            else:
                raise ValueError('unterminated SQL string literal')
            tokens.append(('string', ''.join(value)))
        elif character in '"`[':
            closing = ']' if character == '[' else character
            index += 1
            value = []
            while index < size:
                if sql[index] == closing:
                    if closing != ']' and index + 1 < size and sql[index + 1] == closing:
                        value.append(closing)
                        index += 2
                    else:
                        index += 1
                        break
                else:
                    value.append(sql[index])
                    index += 1
            else:
                raise ValueError('unterminated quoted identifier')
            tokens.append(('quoted', ''.join(value).casefold()))
        elif character.isalpha() or character == '_' or ord(character) >= 128:
            start = index
            index += 1
            while index < size and (sql[index].isalnum() or sql[index] in '_$' or ord(sql[index]) >= 128):
                index += 1
            tokens.append(('word', sql[start:index].casefold()))
        elif character.isdigit():
            start = index
            index += 1
            while index < size and sql[index].isdigit():
                index += 1
            tokens.append(('number', sql[start:index]))
        elif sql[index:index + 2] in ('<=', '>=', '<>', '!=', '=='):
            tokens.append(('operator', sql[index:index + 2]))
            index += 2
        elif character in '(),;=<>+-*/.':
            tokens.append(('operator' if character in '=<>+-*/' else 'punctuation', character))
            index += 1
        else:
            raise ValueError('unsupported character in table DDL')
    return tokens


def _check_expressions(sql):
    """Return CHECK bodies from one complete CREATE TABLE statement.

    The supported grammar is intentionally narrow: CREATE TABLE, an optional
    IF NOT EXISTS, a table name and exactly one parenthesised table body.  This
    is sufficient for sqlite_master DDL produced by this application and lets
    startup reject malformed metadata without pretending to parse all SQL.
    """
    tokens = _schema_tokens(sql)
    if len(tokens) < 2 or tokens[0] != ('word', 'create') or tokens[1] != ('word', 'table'):
        raise ValueError('unexpected table DDL')
    index = 2
    if tokens[index:index + 3] == [('word', 'if'), ('word', 'not'), ('word', 'exists')]:
        index += 3
    if index >= len(tokens) or tokens[index][0] not in ('word', 'quoted'):
        raise ValueError('missing table name')
    index += 1
    if index >= len(tokens) or tokens[index] != ('punctuation', '('):
        raise ValueError('missing table body')
    body_start, depth, index = index, 1, index + 1
    while index < len(tokens) and depth:
        token = tokens[index]
        if token == ('punctuation', '('):
            depth += 1
        elif token == ('punctuation', ')'):
            depth -= 1
        elif token == ('punctuation', ';'):
            raise ValueError('unexpected statement terminator in table body')
        index += 1
    if depth:
        raise ValueError('unbalanced table body')
    if tokens[index:] not in ([], [('punctuation', ';')]):
        raise ValueError('unexpected tokens after table body')
    body = tokens[body_start + 1:index - 1]
    expressions = []
    index = 0
    while index < len(body):
        if body[index] != ('word', 'check'):
            index += 1
            continue
        if index + 1 >= len(body) or body[index + 1] != ('punctuation', '('):
            raise ValueError('malformed CHECK constraint')
        depth, end = 1, index + 2
        while end < len(body) and depth:
            if body[end] == ('punctuation', '('):
                depth += 1
            elif body[end] == ('punctuation', ')'):
                depth -= 1
            end += 1
        if depth or end == index + 3:
            raise ValueError('malformed CHECK constraint')
        expressions.append(body[index + 2:end - 1])
        index = end
    return expressions


def _strip_outer_parentheses(tokens):
    while len(tokens) >= 2 and tokens[0] == ('punctuation', '(') and tokens[-1] == ('punctuation', ')'):
        depth = 0
        encloses_all = True
        for index, token in enumerate(tokens):
            if token == ('punctuation', '('):
                depth += 1
            elif token == ('punctuation', ')'):
                depth -= 1
                if depth == 0 and index != len(tokens) - 1:
                    encloses_all = False
                    break
            if depth < 0:
                raise ValueError('unbalanced CHECK expression')
        if depth or not encloses_all:
            break
        tokens = tokens[1:-1]
    return tokens


def _check_predicates(expressions):
    """Split CHECK expressions on top-level AND only; OR remains non-matching."""
    predicates = []
    for expression in expressions:
        expression = _strip_outer_parentheses(expression)
        depth, start = 0, 0
        parts = []
        for index, token in enumerate(expression):
            if token == ('punctuation', '('):
                depth += 1
            elif token == ('punctuation', ')'):
                depth -= 1
                if depth < 0:
                    raise ValueError('unbalanced CHECK expression')
            elif depth == 0 and token == ('word', 'and'):
                parts.append(expression[start:index])
                start = index + 1
        if depth:
            raise ValueError('unbalanced CHECK expression')
        parts.append(expression[start:])
        for part in parts:
            part = _strip_outer_parentheses(part)
            if not part:
                raise ValueError('empty CHECK predicate')
            predicates.append(tuple(('identifier' if kind in ('word', 'quoted') else kind, value)
                                    for kind, value in part))
    return predicates


REQUIRED_CHECKS = {
    'goals': {
        'length(trim(title)) > 0': (
            ('identifier', 'length'), ('punctuation', '('), ('identifier', 'trim'),
            ('punctuation', '('), ('identifier', 'title'), ('punctuation', ')'),
            ('punctuation', ')'), ('operator', '>'), ('number', '0')),
        'length(title) <= 100': (
            ('identifier', 'length'), ('punctuation', '('), ('identifier', 'title'),
            ('punctuation', ')'), ('operator', '<='), ('number', '100')),
        'target_amount > 0': (
            ('identifier', 'target_amount'), ('operator', '>'), ('number', '0')),
        'saved_amount >= 0': (
            ('identifier', 'saved_amount'), ('operator', '>='), ('number', '0')),
        'saved_amount <= target_amount': (
            ('identifier', 'saved_amount'), ('operator', '<='), ('identifier', 'target_amount')),
    },
    'idempotency_records': {
        'length(idempotency_key) = 36': (
            ('identifier', 'length'), ('punctuation', '('), ('identifier', 'idempotency_key'),
            ('punctuation', ')'), ('operator', '='), ('number', '36')),
        'length(request_fingerprint) = 64': (
            ('identifier', 'length'), ('punctuation', '('), ('identifier', 'request_fingerprint'),
            ('punctuation', ')'), ('operator', '='), ('number', '64')),
        'length(response_body) <= 16384': (
            ('identifier', 'length'), ('punctuation', '('), ('identifier', 'response_body'),
            ('punctuation', ')'), ('operator', '<='), ('number', '16384')),
    },
}


def _validate_check_constraints(connection, table):
    row = connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    try:
        predicates = set(_check_predicates(_check_expressions(row[0] if row else None)))
    except (TypeError, ValueError):
        raise RuntimeError(f'Incompatible database schema: {table} has malformed CHECK constraints') from None
    for description, required in REQUIRED_CHECKS[table].items():
        if required not in predicates:
            raise RuntimeError(f'Incompatible database schema: {table} missing CHECK ({description})')


def check_database(path):
    # Read-only check: a WSGI import must never migrate or create a database.
    with closing(connect(path, readonly=True)) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version != SCHEMA_VERSION:
            raise RuntimeError('Database schema requires an explicit migration')
        required = {
            'users': {'id', 'username', 'password_hash'},
            'transactions': {'id', 'type', 'amount', 'category', 'description', 'date', 'user_id'},
            'auth_sessions': {'token_hash', 'user_id', 'expires_at'},
            'login_attempts': {'id', 'ip_hash', 'username_hash', 'attempted_at'},
            'goals': {'id', 'user_id', 'title', 'target_amount', 'saved_amount', 'deadline', 'created_at'},
            'idempotency_records': {'user_id', 'idempotency_key', 'operation', 'resource_id', 'request_fingerprint', 'response_status', 'response_body', 'created_at', 'expires_at'},
        }
        indexes = {'idx_transactions_user_id': ('transactions', ['user_id']),
                   'idx_auth_sessions_user': ('auth_sessions', ['user_id']),
                   'idx_auth_sessions_expiry': ('auth_sessions', ['expires_at']),
                   'idx_attempt_ip_time': ('login_attempts', ['ip_hash', 'attempted_at']),
                   'idx_attempt_user_time': ('login_attempts', ['username_hash', 'attempted_at']),
                   'idx_attempt_time': ('login_attempts', ['attempted_at']),
                   'idx_goals_user_id': ('goals', ['user_id']),
                   'idx_idempotency_expiry': ('idempotency_records', ['expires_at'])}
        integer_columns = {'id', 'user_id', 'amount', 'target_amount', 'saved_amount', 'expires_at', 'attempted_at', 'resource_id', 'response_status', 'created_at'}
        required_not_null = {'users': {'username', 'password_hash'},
                             'auth_sessions': {'user_id', 'expires_at'},
                             'login_attempts': {'ip_hash', 'username_hash', 'attempted_at'},
                             'goals': {'user_id', 'title', 'target_amount', 'saved_amount', 'created_at'},
                             'idempotency_records': {'user_id', 'idempotency_key', 'operation', 'request_fingerprint', 'response_status', 'response_body', 'created_at', 'expires_at'}}
        for table, columns in required.items():
            actual = {row[1]: row for row in connection.execute(f'PRAGMA table_info({table})')}
            if not columns <= actual.keys():
                raise RuntimeError('Incompatible database schema')
            for column in columns:
                expected_type = 'INTEGER' if column in integer_columns and not (table == 'goals' and column == 'created_at') else 'TEXT'
                if actual[column][2].upper() != expected_type:
                    raise RuntimeError('Incompatible database column types')
            if any(not actual[column][3] for column in required_not_null.get(table, set())):
                raise RuntimeError('Incompatible database null constraints')
            pk = 'token_hash' if table == 'auth_sessions' else ('id' if table != 'idempotency_records' else None)
            if pk and not actual[pk][5]:
                raise RuntimeError('Incompatible database primary key')
        for name, (table, columns) in indexes.items():
            found = {row[1] for row in connection.execute(f'PRAGMA index_list({table})')}
            actual = [row[2] for row in connection.execute(f'PRAGMA index_info({name})')]
            if name not in found or actual != columns:
                raise RuntimeError('Incompatible database indexes')
        for table, column in [('transactions','user_id'), ('auth_sessions','user_id'), ('goals','user_id'), ('idempotency_records','user_id')]:
            fks = {(row[2], row[3], row[4]) for row in connection.execute(f'PRAGMA foreign_key_list({table})')}
            if ('users', column, 'id') not in fks:
                raise RuntimeError('Incompatible database foreign keys')
        for table, columns in [('users', ['username']), ('idempotency_records', ['user_id', 'idempotency_key'])]:
            unique = [row[1] for row in connection.execute(f'PRAGMA index_list({table})') if row[2] and not row[4]]
            if not any([r[2] for r in connection.execute(f'PRAGMA index_info("{name}")')] == columns for name in unique):
                raise RuntimeError('Incompatible database unique constraints')
        for table in REQUIRED_CHECKS:
            _validate_check_constraints(connection, table)


def migrate_database(path):
    """Explicit migration only; caller is responsible for a verified backup."""
    with closing(connect(path, create=True)) as connection:
        try:
            connection.execute('BEGIN IMMEDIATE')
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if version == 1:
                connection.commit()
                return
            if version != 0:
                raise RuntimeError('Unsupported database schema version')
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'users' in tables:
                raise RuntimeError('Unexpected existing users table')
            connection.execute('''CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL
            )''')
            if 'transactions' in tables:
                columns = {row[1] for row in connection.execute('PRAGMA table_info(transactions)')}
                if columns != {'id', 'type', 'amount', 'category', 'description', 'date'}:
                    raise RuntimeError('Unexpected transactions schema')
                connection.execute('ALTER TABLE transactions ADD COLUMN user_id INTEGER REFERENCES users(id)')
            else:
                connection.execute('''CREATE TABLE transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type TEXT NOT NULL CHECK (type IN ('income', 'expense')),
                    amount INTEGER NOT NULL CHECK (amount > 0),
                    category TEXT, description TEXT, date TEXT NOT NULL,
                    user_id INTEGER REFERENCES users(id)
                )''')
            connection.execute('CREATE INDEX idx_transactions_user_id ON transactions(user_id)')
            if connection.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('Foreign key check failed')
            connection.execute('PRAGMA user_version = 1')
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def migrate_security_v2(path):
    """Explicitly upgrade schema v1; caller must back up first."""
    with closing(connect(path)) as connection:
        try:
            connection.execute('BEGIN IMMEDIATE')
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if version == 2:
                connection.commit()
                return
            if version != 1:
                raise RuntimeError('Security migration requires schema version 1')
            connection.execute('''CREATE TABLE auth_sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                expires_at INTEGER NOT NULL
            )''')
            connection.execute('CREATE INDEX idx_auth_sessions_user ON auth_sessions(user_id)')
            connection.execute('CREATE INDEX idx_auth_sessions_expiry ON auth_sessions(expires_at)')
            connection.execute('''CREATE TABLE login_attempts (
                id INTEGER PRIMARY KEY, ip_hash TEXT NOT NULL,
                username_hash TEXT NOT NULL, attempted_at INTEGER NOT NULL
            )''')
            connection.execute('CREATE INDEX idx_attempt_ip_time ON login_attempts(ip_hash, attempted_at)')
            connection.execute('CREATE INDEX idx_attempt_user_time ON login_attempts(username_hash, attempted_at)')
            connection.execute('CREATE INDEX idx_attempt_time ON login_attempts(attempted_at)')
            if connection.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('Foreign key check failed')
            connection.execute('PRAGMA user_version = 2')
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def reserve_login_attempt(path, ip_hash, username_hash, now, window, ip_limit, user_limit):
    """Atomically reserve an attempt for both keys; return retry seconds or zero."""
    with closing(connect(path)) as connection:
        try:
            connection.execute('BEGIN IMMEDIATE')
            cutoff = now - window
            connection.execute("DELETE FROM login_attempts WHERE id IN (SELECT id FROM login_attempts WHERE ip_hash NOT LIKE 'reg:%' AND attempted_at <= ? LIMIT 100)", (cutoff,))
            retry = 0
            for column, key, limit in (('ip_hash', ip_hash, ip_limit), ('username_hash', username_hash, user_limit)):
                count, oldest = connection.execute(
                    f'SELECT COUNT(*), MIN(attempted_at) FROM login_attempts WHERE {column} = ? AND attempted_at > ?', (key, cutoff)
                ).fetchone()
                if count >= limit:
                    retry = max(retry, oldest + window - now)
            if not retry:
                connection.execute('INSERT INTO login_attempts (ip_hash, username_hash, attempted_at) VALUES (?, ?, ?)',
                                   (ip_hash, username_hash, now))
            connection.commit()
            return retry
        except Exception:
            connection.rollback()
            raise


def reserve_registration_attempt(path, ip_hash, now, window, limit):
    """Reserve one IP attempt atomically, without affecting login limits."""
    with write_transaction(path) as connection:
        cutoff = now - window
        connection.execute("DELETE FROM login_attempts WHERE id IN (SELECT id FROM login_attempts WHERE ip_hash LIKE 'reg:%' AND attempted_at <= ? LIMIT 100)", (cutoff,))
        count, oldest = connection.execute('SELECT COUNT(*), MIN(attempted_at) FROM login_attempts WHERE ip_hash = ? AND attempted_at > ?', (ip_hash, cutoff)).fetchone()
        if count >= limit:
            return max(1, oldest + window - now)
        connection.execute('INSERT INTO login_attempts (ip_hash, username_hash, attempted_at) VALUES (?, ?, ?)', (ip_hash, 'registration', now))
        return 0

def create_session(path, token_hash, user_id, expires_at, now):
    with closing(connect(path)) as connection, connection:
        connection.execute('DELETE FROM auth_sessions WHERE expires_at <= ?', (now,))
        connection.execute('INSERT INTO auth_sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)',
                           (token_hash, user_id, expires_at))


def get_session_user(path, token_hash, now):
    with closing(connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute('''SELECT users.id, users.username FROM auth_sessions
            JOIN users ON users.id = auth_sessions.user_id
            WHERE token_hash = ? AND expires_at > ?''', (token_hash, now)).fetchone()


def revoke_session(path, token_hash):
    with closing(connect(path)) as connection, connection:
        connection.execute('DELETE FROM auth_sessions WHERE token_hash = ?', (token_hash,))


def revoke_user_sessions(path, user_id):
    """Use in the same security workflow as a password reset or compromise."""
    with closing(connect(path)) as connection, connection:
        connection.execute('DELETE FROM auth_sessions WHERE user_id = ?', (user_id,))


def create_user(username, password_hash, path):
    with closing(connect(path)) as connection, connection:
        connection.execute('INSERT INTO users (username, password_hash) VALUES (?, ?)', (username, password_hash))


def find_user(username, path):
    with closing(connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute('SELECT id, username, password_hash FROM users WHERE username = ?', (username,)).fetchone()


def get_user(user_id, path):
    with closing(connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute('SELECT id, username FROM users WHERE id = ?', (user_id,)).fetchone()


class FinancialConflict(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@contextmanager
def write_transaction(path):
    with closing(connect(path)) as connection:
        try:
            connection.execute('BEGIN IMMEDIATE')
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def snapshot(connection, user_id):
    total = sum(amount if kind == 'income' else -amount for kind, amount in
                connection.execute('SELECT type, amount FROM transactions WHERE user_id = ?', (user_id,)))
    reserved = sum(row[0] for row in connection.execute('SELECT saved_amount FROM goals WHERE user_id = ?', (user_id,)))
    return {'total_balance': total, 'reserved_savings': reserved, 'available_balance': total - reserved}


def assert_reserves(connection, user_id):
    state = snapshot(connection, user_id)
    if state['reserved_savings'] > 0 and state['available_balance'] < 0:
        raise FinancialConflict('reserved_funds_conflict')


def add_transaction(user_id, transaction_type, amount, category, description, date, path):
    with write_transaction(path) as connection:
        connection.execute('INSERT INTO transactions (user_id, type, amount, category, description, date) VALUES (?, ?, ?, ?, ?, ?)',
                           (user_id, transaction_type, amount, category, description, date))
        assert_reserves(connection, user_id)


def update_transaction(user_id, transaction_id, transaction_type, amount, category, description, date, path):
    with write_transaction(path) as connection:
        cursor = connection.execute('UPDATE transactions SET type = ?, amount = ?, category = ?, description = ?, date = ? WHERE id = ? AND user_id = ?',
                                    (transaction_type, amount, category, description, date, transaction_id, user_id))
        assert_reserves(connection, user_id)
        return cursor.rowcount > 0


def delete_transaction(user_id, transaction_id, path):
    with write_transaction(path) as connection:
        cursor = connection.execute('DELETE FROM transactions WHERE id = ? AND user_id = ?', (transaction_id, user_id))
        assert_reserves(connection, user_id)
        return cursor.rowcount > 0


def get_transactions(user_id, path):
    with closing(connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute('''SELECT id, type, amount, category, description, date
            FROM transactions WHERE user_id = ?''', (user_id,))]


def get_balance(user_id, path):
    transactions = get_transactions(user_id, path)
    income = sum(t['amount'] for t in transactions if t['type'] == 'income')
    expense = sum(t['amount'] for t in transactions if t['type'] == 'expense')
    return {'income': income, 'expense': expense, 'balance': income - expense}


def migrate_goals_v3(path):
    with write_transaction(path) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 3:
            return
        if version != 2:
            raise RuntimeError('Goals migration requires schema version 2')
        connection.execute("""CREATE TABLE goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            title TEXT NOT NULL CHECK (length(trim(title)) > 0 AND length(title) <= 100),
            target_amount INTEGER NOT NULL CHECK (target_amount > 0),
            saved_amount INTEGER NOT NULL DEFAULT 0 CHECK (saved_amount >= 0 AND saved_amount <= target_amount),
            deadline TEXT, created_at TEXT NOT NULL
        )""")
        connection.execute('CREATE INDEX idx_goals_user_id ON goals(user_id)')
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('Foreign key check failed')
        connection.execute('PRAGMA user_version = 3')


def goal_row(connection, user_id, goal_id):
    connection.row_factory = sqlite3.Row
    row = connection.execute('SELECT id, title, target_amount, saved_amount, deadline, created_at FROM goals WHERE id = ? AND user_id = ?', (goal_id, user_id)).fetchone()
    return dict(row) if row else None


def list_goals(path, user_id):
    with closing(connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute('SELECT id, title, target_amount, saved_amount, deadline, created_at FROM goals WHERE user_id = ? ORDER BY id', (user_id,))]


def goal_summary(path, user_id):
    with closing(connect(path)) as connection:
        connection.execute('BEGIN')
        return snapshot(connection, user_id)


def create_goal(path, user_id, title, target, deadline, created_at):
    with write_transaction(path) as connection:
        cur = connection.execute('INSERT INTO goals (user_id, title, target_amount, deadline, created_at) VALUES (?, ?, ?, ?, ?)', (user_id, title, target, deadline, created_at))
        return goal_row(connection, user_id, cur.lastrowid)


def change_goal(path, user_id, goal_id, title, target, deadline):
    with write_transaction(path) as connection:
        goal = goal_row(connection, user_id, goal_id)
        if goal is None:
            return None
        if target < goal['saved_amount']:
            raise FinancialConflict('target_below_saved')
        connection.execute('UPDATE goals SET title = ?, target_amount = ?, deadline = ? WHERE id = ? AND user_id = ?', (title, target, deadline, goal_id, user_id))
        return goal_row(connection, user_id, goal_id)


def remove_goal(path, user_id, goal_id, expected_saved=None):
    with write_transaction(path) as connection:
        if expected_saved is not None:
            goal = goal_row(connection, user_id, goal_id)
            if goal is None:
                return False
            if goal['saved_amount'] != expected_saved:
                raise FinancialConflict('goal_changed')
        return connection.execute('DELETE FROM goals WHERE id = ? AND user_id = ?', (goal_id, user_id)).rowcount > 0


def move_goal_funds(path, user_id, goal_id, amount, deposit):
    with write_transaction(path) as connection:
        goal = goal_row(connection, user_id, goal_id)
        if goal is None:
            return None
        state = snapshot(connection, user_id)
        if deposit:
            if amount > state['available_balance']:
                raise FinancialConflict('insufficient_available')
            if amount > goal['target_amount'] - goal['saved_amount']:
                raise FinancialConflict('exceeds_goal_target')
            new_saved = goal['saved_amount'] + amount
        else:
            if amount > goal['saved_amount']:
                raise FinancialConflict('insufficient_goal_funds')
            new_saved = goal['saved_amount'] - amount
        connection.execute('UPDATE goals SET saved_amount = ? WHERE id = ? AND user_id = ?', (new_saved, goal_id, user_id))
        return {'goal': goal_row(connection, user_id, goal_id), 'summary': snapshot(connection, user_id)}


def migrate_idempotency_v4(path):
    with write_transaction(path) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 4:
            return
        if version != 3:
            raise RuntimeError('Idempotency migration requires schema version 3')
        connection.execute("""CREATE TABLE idempotency_records (
            user_id INTEGER NOT NULL REFERENCES users(id),
            idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) = 36),
            operation TEXT NOT NULL, resource_id INTEGER,
            request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint) = 64),
            response_status INTEGER NOT NULL,
            response_body TEXT NOT NULL CHECK(length(response_body) <= 16384),
            created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
            UNIQUE(user_id, idempotency_key)
        )""")
        connection.execute('CREATE INDEX idx_idempotency_expiry ON idempotency_records(expires_at)')
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('Foreign key check failed')
        connection.execute('PRAGMA user_version = 4')


def idempotent_financial_operation(path, user_id, key, operation, resource_id, values):
    canonical = json.dumps([1, operation, resource_id, values], ensure_ascii=True, separators=(',', ':'))
    fingerprint = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    now = int(time.time())
    with write_transaction(path) as connection:
        connection.execute('DELETE FROM idempotency_records WHERE rowid IN (SELECT rowid FROM idempotency_records WHERE expires_at <= ? ORDER BY expires_at LIMIT 100)', (now,))
        row = connection.execute('SELECT request_fingerprint, response_status, response_body FROM idempotency_records WHERE user_id = ? AND idempotency_key = ?', (user_id, key)).fetchone()
        if row:
            if row[0] != fingerprint:
                raise FinancialConflict('idempotency_key_conflict')
            return row[1], json.loads(row[2]), True
        if operation == 'transaction':
            connection.execute('INSERT INTO transactions (user_id, type, amount, category, description, date) VALUES (?, ?, ?, ?, ?, ?)', (user_id, *values))
            assert_reserves(connection, user_id)
            status, result = 201, {'message': 'Transaction created'}
        else:
            goal = goal_row(connection, user_id, resource_id) if resource_id <= 2**63 - 1 else None
            if goal is None:
                return 404, {'error': 'Goal not found', 'code': 'goal_not_found'}, False
            amount = values[0]
            state = snapshot(connection, user_id)
            if operation == 'deposit':
                if amount > state['available_balance']:
                    raise FinancialConflict('insufficient_available')
                if amount > goal['target_amount'] - goal['saved_amount']:
                    raise FinancialConflict('exceeds_goal_target')
                new_saved = goal['saved_amount'] + amount
            else:
                if amount > goal['saved_amount']:
                    raise FinancialConflict('insufficient_goal_funds')
                new_saved = goal['saved_amount'] - amount
            connection.execute('UPDATE goals SET saved_amount = ? WHERE id = ? AND user_id = ?', (new_saved, resource_id, user_id))
            status, result = 200, {'goal': goal_row(connection, user_id, resource_id), 'summary': snapshot(connection, user_id)}
        body = json.dumps(result, ensure_ascii=True, separators=(',', ':'))
        connection.execute('INSERT INTO idempotency_records (user_id, idempotency_key, operation, resource_id, request_fingerprint, response_status, response_body, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (user_id, key, operation, resource_id, fingerprint, status, body, now, now + 30 * 86400))
        return status, result, False
