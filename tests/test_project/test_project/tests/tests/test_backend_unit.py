import pickle
import uuid

import celery
from celery import states
from django import test

from celery_amqp_backend import (
    AMQPBackend,
    AMQPBacklogLimitExceededException,
    AMQPWaitEmptyException,
    AMQPWaitTimeoutException,
)

__all__ = [
    "BackendUnitTestCase",
]


class BackendUnitTestCase(test.SimpleTestCase):
    """
    Tests for the result backend that use the in-memory transport, and thus need neither a broker nor a worker.
    """

    def setUp(self):
        self.app = celery.Celery(
            "unit_tests",
            broker="memory://",
            backend="celery_amqp_backend.AMQPBackend://",
            set_as_current=False,
        )
        self.addCleanup(self.app.close)
        self.backend = self.app.backend
        self.task_id = str(uuid.uuid4())

    def test_as_uri(self):
        self.assertEqual(
            self.backend.as_uri(),
            "celery_amqp_backend.backend.AMQPBackend://",
        )

    def test_unsupported_operations(self):
        for method, args in (
            ("reload_task_result", ("id",)),
            ("reload_group_result", ("id",)),
            ("save_group", ("id", None)),
            ("restore_group", ("id",)),
            ("delete_group", ("id",)),
            ("add_to_chord", ("id", None)),
        ):
            with self.subTest(method=method):
                with self.assertRaisesMessage(
                    NotImplementedError,
                    f"{method} is not supported by this backend.",
                ):
                    getattr(self.backend, method)(*args)

    def test_pickle_keeps_configuration(self):
        backend = AMQPBackend(
            self.app,
            exchange="custom",
            exchange_type="topic",
            persistent=False,
            serializer="json",
            auto_delete=False,
            expires=30,
        )

        restored = pickle.loads(pickle.dumps(backend))

        self.assertEqual(restored.exchange.name, "custom")
        self.assertEqual(restored.exchange.type, "topic")
        self.assertIs(restored.persistent, False)
        self.assertEqual(restored.serializer, "json")
        self.assertIs(restored.auto_delete, False)
        self.assertEqual(restored.expires, 30)

    def test_get_task_meta_pending(self):
        self.assertEqual(
            self.backend.get_task_meta(self.task_id),
            {"status": states.PENDING, "result": None},
        )

    def test_get_task_meta_returns_latest_state(self):
        self.backend.store_result(self.task_id, None, states.STARTED)
        self.backend.store_result(self.task_id, 3, states.SUCCESS)

        # The latest message is put back to the queue, so reading it again has to give the same result.
        for _ in range(2):
            meta = self.backend.get_task_meta(self.task_id)
            self.assertEqual(meta["status"], states.SUCCESS)
            self.assertEqual(meta["result"], 3)

    def test_get_task_meta_backlog_limit(self):
        self.backend.store_result(self.task_id, None, states.STARTED)
        self.backend.store_result(self.task_id, 3, states.SUCCESS)

        with self.assertRaisesMessage(AMQPBacklogLimitExceededException, self.task_id):
            self.backend.get_task_meta(self.task_id, backlog_limit=1)

    def test_get_many_triggers_callbacks(self):
        messages = []
        intervals = []
        self.backend.store_result(self.task_id, 3, states.SUCCESS)

        results = dict(
            self.backend.get_many(
                [self.task_id],
                timeout=1,
                on_message=messages.append,
                on_interval=lambda: intervals.append(True),
            ),
        )

        self.assertEqual(results[self.task_id]["result"], 3)
        self.assertEqual([m["task_id"] for m in messages], [self.task_id])
        self.assertEqual(len(intervals), 1)

    def test_wait_for_uses_cache_until_forgotten(self):
        # Celery disables the result cache by default.
        backend = AMQPBackend(self.app, max_cached_results=10)
        backend.store_result(self.task_id, 3, states.SUCCESS)
        first = backend.wait_for(self.task_id, timeout=1)

        # The message is consumed by now, so further results can only come from the cache.
        self.assertEqual(backend.wait_for(self.task_id, timeout=0.1), first)
        self.assertEqual(
            dict(backend.get_many([self.task_id], timeout=0.1)),
            {self.task_id: first},
        )

        backend.forget(self.task_id)
        with self.assertRaises(AMQPWaitTimeoutException):
            backend.wait_for(self.task_id, timeout=0.1)

    def test_wait_for_without_any_result(self):
        self.backend.get_many = lambda *args, **kwargs: iter(())

        with self.assertRaisesMessage(AMQPWaitEmptyException, self.task_id):
            self.backend.wait_for(self.task_id)
