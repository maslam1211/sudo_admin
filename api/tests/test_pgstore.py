"""api.pgstore: the PostgreSQL document store behaves like Firestore where code relies on it."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from django.test import TestCase, override_settings
from google.api_core.exceptions import AlreadyExists, NotFound
from google.cloud.firestore_v1 import transforms
from google.cloud.firestore_v1.base_query import FieldFilter

from api import firebase
from api.models import FirestoreDocument
from api.pgstore import PgClient, PgDocumentReference

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


class PgStoreTests(TestCase):
    def setUp(self):
        self.db = PgClient()
        users = self.db.collection('users')
        users.document('a').set({'name': 'Asha', 'age': 30, 'tags': ['x', 'y'], 'createdAt': T0,
                                 'address': {'city': 'Kochi', 'pin': '682001'}})
        users.document('b').set({'name': 'Binu', 'age': 25.0, 'tags': ['y'], 'createdAt': T0 + timedelta(days=1)})
        users.document('c').set({'name': 'Chitra', 'age': True, 'createdAt': T0 + timedelta(days=2)})
        users.document('d').set({'name': 'Dev'})

    def ids(self, query):
        return [s.id for s in query.stream()]

    # ── reads ──
    def test_get_and_types_round_trip(self):
        snap = self.db.collection('users').document('a').get()
        self.assertTrue(snap.exists)
        self.assertEqual(snap.get('address.city'), 'Kochi')
        self.assertEqual(snap.to_dict()['createdAt'], T0)
        with self.assertRaises(KeyError):
            snap.get('missing')
        self.assertFalse(self.db.collection('users').document('zz').get().exists)
        self.assertIsNone(self.db.collection('users').document('zz').get().to_dict())

    def test_where_semantics(self):
        users = self.db.collection('users')
        self.assertEqual(self.ids(users.where('age', '==', 25)), ['b'])            # 25 == 25.0
        self.assertEqual(self.ids(users.where('age', '==', 1)), [])                # bool is not a number
        self.assertEqual(self.ids(users.where('age', '>', 20)), ['a', 'b'])        # bool excluded from ranges
        self.assertEqual(self.ids(users.where('tags', 'array_contains', 'y')), ['a', 'b'])
        self.assertEqual(self.ids(users.where('name', 'in', ['Dev', 'Asha'])), ['a', 'd'])
        self.assertEqual(self.ids(users.where('age', '!=', 30)), ['b', 'c'])       # missing field excluded
        self.assertEqual(self.ids(users.where('address.city', '==', 'Kochi')), ['a'])
        self.assertEqual(self.ids(users.where(filter=FieldFilter('createdAt', '>=', T0 + timedelta(days=1)))),
                         ['b', 'c'])
        self.assertEqual(self.ids(users.where('__name__', '==', 'c')), ['c'])

    def test_order_limit_count(self):
        users = self.db.collection('users')
        q = users.order_by('createdAt', direction='DESCENDING')
        self.assertEqual(self.ids(q), ['c', 'b', 'a'])                             # 'd' has no createdAt
        self.assertEqual(self.ids(q.limit(2)), ['c', 'b'])
        self.assertEqual(users.count().get()[0][0].value, 4)
        self.assertEqual(users.where('tags', 'array_contains', 'y').count().get()[0][0].value, 2)
        self.assertEqual([s.to_dict() for s in users.where('name', '==', 'Dev').select(['name']).stream()],
                         [{'name': 'Dev'}])

    # ── writes ──
    def test_set_merge_update_and_transforms(self):
        ref = self.db.collection('users').document('a')
        ref.set({'address': {'pin': '682002'}, 'n': 1}, merge=True)
        self.assertEqual(ref.get().to_dict()['address'], {'city': 'Kochi', 'pin': '682002'})
        ref.update({'address.city': 'Thrissur', 'n': transforms.Increment(2),
                    'tags': transforms.ArrayUnion(['y', 'z']), 'age': transforms.DELETE_FIELD,
                    'seenAt': transforms.SERVER_TIMESTAMP})
        data = ref.get().to_dict()
        self.assertEqual((data['address']['city'], data['n'], data['tags']), ('Thrissur', 3, ['x', 'y', 'z']))
        self.assertNotIn('age', data)
        self.assertIsInstance(data['seenAt'], datetime)
        ref.update({'tags': transforms.ArrayRemove(['x'])})
        self.assertEqual(ref.get().get('tags'), ['y', 'z'])
        ref.set({'only': True})
        self.assertEqual(ref.get().to_dict(), {'only': True})

    def test_update_missing_and_create_existing_fail(self):
        with self.assertRaises(NotFound):
            self.db.collection('users').document('zz').update({'a': 1})
        with self.assertRaises(AlreadyExists):
            self.db.collection('users').document('a').create({'a': 1})
        _, ref = self.db.collection('users').add({'name': 'New'})
        self.assertEqual(len(ref.id), 20)
        self.assertEqual(ref.get().get('name'), 'New')

    def test_delete_keeps_history_and_recreate(self):
        ref = self.db.collection('users').document('b')
        ref.delete()
        self.assertFalse(ref.get().exists)
        row = FirestoreDocument.objects.get(path='users/b')
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.data['name'], 'Binu')
        self.assertNotIn('b', self.ids(self.db.collection('users')))
        ref.set({'name': 'Binu again'}, merge=True)
        self.assertEqual(ref.get().to_dict(), {'name': 'Binu again'})            # old fields not resurrected

    def test_subcollections_and_listing(self):
        self.db.collection('ghost').document('g1').collection('items').document('i1').set({'v': 1})
        self.assertEqual([r.id for r in self.db.collection('ghost').list_documents()], ['g1'])
        self.assertFalse(self.db.collection('ghost').document('g1').get().exists)
        self.assertEqual([c.id for c in self.db.document('ghost/g1').collections()], ['items'])
        self.assertIn('ghost', [c.id for c in self.db.collections()])
        sub = self.db.collection('users', 'a', 'notes')
        sub.document('n1').set({'t': 'hi'})
        self.assertEqual(sub.parent.path, 'users/a')
        self.assertEqual(self.ids(self.db.collection('users').document('a').collection('notes')), ['n1'])

    def test_references_round_trip(self):
        ref = self.db.collection('users').document('a')
        self.db.collection('links').document('l1').set({'to': ref})
        got = self.db.collection('links').document('l1').get().get('to')
        self.assertIsInstance(got, PgDocumentReference)
        self.assertEqual(got, ref)
        self.assertEqual(self.ids(self.db.collection('links').where('to', '==', ref)), ['l1'])

    def test_batch_is_all_or_nothing(self):
        batch = self.db.batch()
        batch.set(self.db.collection('users').document('e'), {'name': 'Ezra'})
        batch.update(self.db.collection('users').document('missing'), {'x': 1})
        with self.assertRaises(NotFound):
            batch.commit()
        self.assertFalse(self.db.collection('users').document('e').get().exists)

    def test_transaction_writes_at_commit_and_rolls_back(self):
        ref = self.db.collection('counters').document('c')
        ref.set({'n': 1})

        @firebase.transactional
        def bump(tx, by):
            n = ref.get(transaction=tx).get('n')
            tx.update(ref, {'n': n + by})
            self.assertEqual(ref.get().get('n'), 1)          # not written until commit
            return n + by

        self.assertEqual(bump(self.db.transaction(), 4), 5)
        self.assertEqual(ref.get().get('n'), 5)

        def boom(tx):
            tx.update(ref, {'n': 99})
            raise ValueError('stop')

        with self.assertRaises(ValueError):
            firebase.run_transaction(self.db, boom)
        self.assertEqual(ref.get().get('n'), 5)

    @override_settings(DATA_STORE='postgres')
    def test_switch_returns_postgres_store(self):
        self.assertIsInstance(firebase.firestore_db(), PgClient)
        self.assertTrue(firebase.postgres_is_master())

    @override_settings(DATA_STORE='postgres')
    def test_mirror_never_copies_firestore_after_cutover(self):
        from unittest import mock

        from api import mirror

        with mock.patch.object(mirror, 'mirror_firestore') as copy:
            run = mirror.run_full_mirror(db=object())
        copy.assert_not_called()
        self.assertNotIn('firestore', run.stats)
        self.assertEqual(self.db.collection('users').document('a').get().get('name'), 'Asha')
