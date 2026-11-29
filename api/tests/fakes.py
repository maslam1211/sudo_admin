"""In-memory stand-ins for Firestore and Firebase Auth used by the API tests."""

from __future__ import annotations

import itertools

_ids = itertools.count(1)


class FakeSnap:
    def __init__(self, ref, data):
        self.reference = ref
        self.id = ref.id
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeDocRef:
    def __init__(self, db, path):
        self._db = db
        self.path = path
        self.id = path.rsplit('/', 1)[-1]

    def get(self, transaction=None):
        data = self._db.docs.get(self.path)
        return FakeSnap(self, data)

    def _resolve(self, data, current):
        """Apply Firestore sentinels (Increment, SERVER_TIMESTAMP) like the server."""
        from datetime import datetime, timezone

        from google.cloud.firestore_v1 import transforms

        out = {}
        for key, value in data.items():
            if isinstance(value, transforms.Increment):
                out[key] = (current.get(key) or 0) + value.value
            elif value is transforms.SERVER_TIMESTAMP:
                out[key] = datetime.now(timezone.utc)
            elif isinstance(value, transforms.ArrayUnion):
                existing = list(current.get(key) or [])
                out[key] = existing + [v for v in value.values if v not in existing]
            else:
                out[key] = value
        return out

    @staticmethod
    def _apply(target: dict, resolved: dict) -> dict:
        from google.cloud.firestore_v1 import transforms

        for key, value in resolved.items():
            if value is transforms.DELETE_FIELD:
                target.pop(key, None)
            else:
                target[key] = value
        return target

    def set(self, data, merge=False):
        if self._db.fail_writes:
            raise RuntimeError('write failed')
        current = self._db.docs.get(self.path, {})
        resolved = self._resolve(data, current if merge else {})
        base = self._db.docs[self.path] if merge and self.path in self._db.docs else {}
        self._db.docs[self.path] = self._apply(base, resolved)

    def update(self, data):
        if self.path not in self._db.docs:
            raise KeyError(self.path)
        doc = self._db.docs[self.path]
        flat = {k: v for k, v in data.items() if '.' not in k}
        self._apply(doc, self._resolve(flat, doc))
        for key, value in data.items():      # 'a.b': nested field, as Firestore update() does
            if '.' not in key:
                continue
            *parents, leaf = key.split('.')
            target = doc
            for part in parents:
                target = target.setdefault(part, {})
            self._apply(target, self._resolve({leaf: value}, target))

    def delete(self):
        self._db.docs.pop(self.path, None)

    def collection(self, name):
        return FakeQuery(self._db, f'{self.path}/{name}')

    def collections(self):
        prefix = self.path + '/'
        names = sorted({p[len(prefix):].split('/')[0] for p in self._db.docs if p.startswith(prefix)})
        return [FakeQuery(self._db, f'{self.path}/{n}') for n in names]


class FakeQuery:
    def __init__(self, db, collection_path, filters=(), limit=None):
        self._db = db
        self._path = collection_path
        self.id = collection_path.rsplit('/', 1)[-1]
        self._filters = filters
        self._limit = limit

    def list_documents(self, page_size=None):
        """Every document id, including parents that only hold subcollections."""
        prefix = self._path + '/'
        ids = sorted({p[len(prefix):].split('/')[0] for p in self._db.docs if p.startswith(prefix)})
        return [FakeDocRef(self._db, f'{self._path}/{i}') for i in ids]

    def document(self, doc_id=None):
        return FakeDocRef(self._db, f'{self._path}/{doc_id or f"auto{next(_ids)}"}')

    def add(self, data):
        ref = self.document()
        ref.set(data)
        return None, ref

    def where(self, field=None, op=None, value=None, *, filter=None):
        if filter is not None:
            field, op, value = filter.field_path, filter.op_string, filter.value
        assert op in ('==', 'array_contains'), op
        return FakeQuery(self._db, self._path, self._filters + ((field, op, value),), self._limit)

    def limit(self, n):
        return FakeQuery(self._db, self._path, self._filters, n)

    def order_by(self, field, direction=None):
        return self  # tests don't depend on order

    def stream(self):
        prefix = self._path + '/'
        out = []
        for path, data in self._db.docs.items():
            if not path.startswith(prefix) or '/' in path[len(prefix):]:
                continue
            if all(data.get(f) == v if op == '==' else v in (data.get(f) or [])
                   for f, op, v in self._filters):
                out.append(FakeSnap(FakeDocRef(self._db, path), data))
        return out[: self._limit] if self._limit else out


class FakeTransaction:
    """Writes are applied when the transaction function returns, like Firestore."""

    def __init__(self):
        self._writes = []

    def set(self, ref, data, merge=False):
        self._writes.append(lambda: ref.set(data, merge=merge))

    def update(self, ref, data):
        self._writes.append(lambda: ref.update(data))

    def delete(self, ref):
        self._writes.append(ref.delete)

    def commit(self):
        for write in self._writes:
            write()


def fake_run_transaction(db, fn):
    """Stand-in for api.firebase.run_transaction."""
    tx = FakeTransaction()
    result = fn(tx)
    tx.commit()
    return result


class FakeDB:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.fail_writes = False

    def collection(self, name):
        return FakeQuery(self, name)

    def put(self, path, data):
        self.docs[path] = dict(data)


class UserNotFoundError(Exception):
    pass


class EmailAlreadyExistsError(Exception):
    pass


class FakeUser:
    def __init__(self, uid, phone_number=None, email=None, email_verified=False, disabled=False):
        self.uid = uid
        self.phone_number = phone_number
        self.email = email
        self.email_verified = email_verified
        self.disabled = disabled


class FakeAuth:
    """firebase_admin.auth subset used by the OTP login."""

    UserNotFoundError = UserNotFoundError
    EmailAlreadyExistsError = EmailAlreadyExistsError

    def __init__(self):
        self.users: dict[str, FakeUser] = {}
        self.created: list[str] = []

    def get_user_by_phone_number(self, phone):
        for user in self.users.values():
            if user.phone_number == phone:
                return user
        raise UserNotFoundError(phone)

    def get_user(self, uid):
        if uid not in self.users:
            raise UserNotFoundError(uid)
        return self.users[uid]

    def get_user_by_email(self, email):
        for user in self.users.values():
            if user.email == email:
                return user
        raise UserNotFoundError(email)

    def create_user(self, uid=None, phone_number=None, email=None, email_verified=False):
        if email and any(u.email == email for u in self.users.values()):
            raise EmailAlreadyExistsError(email)
        uid = uid or f'new{next(_ids)}'
        self.users[uid] = FakeUser(uid, phone_number, email=email, email_verified=email_verified)
        self.created.append(uid)
        return self.users[uid]

    _KEEP = object()

    def update_user(self, uid, phone_number=_KEEP, email_verified=_KEEP):
        if phone_number is not FakeAuth._KEEP:
            self.users[uid].phone_number = phone_number
        if email_verified is not FakeAuth._KEEP:
            self.users[uid].email_verified = email_verified

    def delete_user(self, uid):
        if uid not in self.users:
            raise UserNotFoundError(uid)
        del self.users[uid]

    def create_custom_token(self, uid):
        return f'token-for-{uid}'.encode()
