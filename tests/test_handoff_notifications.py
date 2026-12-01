import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event, Thread

import pytest

from database import connect
from vk.adapter import AdapterStatus, VKAdapter
from vk.client import MockVKClient, RealVKClient
from vk.config import VKConfig
from vk.exceptions import TemporaryVKError
from vk.handoffs import read_operator_ids

from test_vk_adapter import callback, message


@pytest.fixture
def system(tmp_path):
    db = tmp_path / "handoffs.db"
    operators = tmp_path / "operators.txt"
    operators.write_text("200\n201\n202\n", encoding="utf-8")
    client = MockVKClient()
    config = VKConfig(operators_path=str(operators))
    adapter = VKAdapter(lambda: connect(db), client, config)
    return adapter, client, operators


def action(notification, index):
    return json.loads(notification.keyboard["buttons"][0][index]["action"]["payload"])


def test_online_delivery_retries_after_restart_without_duplicates(system):
    adapter, client, _ = system
    assert adapter.handle_event(callback("handoff", {"action": "operator"})).response_type == "SWITCHED_TO_OPERATOR"
    assert adapter.handle_event(callback("repeat", {"action": "operator"})).status is AdapterStatus.NO_AUTOREPLY
    adapter.handoff_notifier.flush()
    assert [item.peer_id for item in client.sent] == [100]
    assert "Ответ может занять время" in client.sent[0].text
    client.online_users = {201, 202, 999}
    restarted = VKAdapter(adapter.connection_factory, client, adapter.config)
    restarted.handoff_notifier.flush()
    restarted.handoff_notifier.flush()
    assert [item.peer_id for item in client.sent] == [100, 201, 202]
    assert "VK ID: 100" in client.sent[1].text
    assert action(client.sent[1], 0)["action"] == "handoff_take"
    assert action(client.sent[1], 1)["action"] == "handoff_close"


def test_competing_operators_and_old_buttons(system):
    adapter, client, _ = system
    client.online_users = {200, 201}
    adapter.handle_event(callback("handoff", {"action": "operator"}))
    adapter.handoff_notifier.flush()
    take = action(client.sent[-1], 0)
    close = action(client.sent[-1], 1)
    barrier = Barrier(2)

    def try_take(operator):
        barrier.wait()
        return adapter.handle_event(callback(f"take-{operator}", take, user=operator))

    with ThreadPoolExecutor(2) as pool:
        assert all(result.status is AdapterStatus.PROCESSED for result in pool.map(try_take, (200, 201)))
    winner, = [item["user_id"] for item in client.callbacks if item["text"] == "Обращение закреплено за вами."]
    loser = 401 - winner
    assert any("уже взял" in item["text"] for item in client.callbacks)
    adapter.handle_event(callback("denied", close, user=loser))
    assert "уже взял" in client.callbacks[-1]["text"]
    adapter.handle_event(callback("close", close, user=winner))
    adapter.handle_event(callback("repeat-close", close, user=winner))
    adapter.handoff_notifier.flush()
    assert [item.peer_id for item in client.sent] == [100, 200, 201, 100]
    assert "снова включён" in client.sent[-1].text
    assert "/" not in client.sent[-1].text
    adapter.handle_event(callback("new-handoff", {"action": "operator"}))
    adapter.handle_event(callback("stale", close, user=winner))
    with closing(adapter.connection_factory()) as db:
        assert db.execute("SELECT mode FROM users WHERE vk_user_id=100").fetchone()[0] == "operator"


def test_permission_reloads_and_rejects_forwarded_buttons(system):
    adapter, client, operators = system
    client.online_users = {200}
    adapter.handle_event(callback("handoff", {"action": "operator"}))
    adapter.handoff_notifier.flush()
    take, close = action(client.sent[-1], 0), action(client.sent[-1], 1)
    assert adapter.handle_event(callback("group", close, user=200, peer=2_000_000_001)).status is AdapterStatus.INVALID_EVENT
    assert adapter.handle_event(callback("outsider", close, user=900)).status is AdapterStatus.INVALID_EVENT
    adapter.handle_event(callback("not-recipient", close, user=201))
    assert "недоступно" in client.callbacks[-1]["text"]
    adapter.handle_event(callback("take", take, user=200))
    operators.write_text("wrong\n", encoding="utf-8")
    assert adapter.handle_event(callback("invalid-file", close, user=200)).status is AdapterStatus.INVALID_EVENT
    with closing(adapter.connection_factory()) as db:
        assert db.execute("SELECT assigned_to FROM operator_handoffs").fetchone()[0] == 200
    operators.write_text("201\n", encoding="utf-8")
    assert adapter.handle_event(callback("removed-user", close, user=200)).status is AdapterStatus.INVALID_EVENT
    client.online_users = {201}
    adapter.handoff_notifier.flush()
    assert client.sent[-1].peer_id == 201
    adapter.handle_event(callback("new-assignee", action(client.sent[-1], 1), user=201))
    adapter.handoff_notifier.flush()
    assert client.sent[-1].peer_id == 100


def test_reuses_random_id_after_ambiguous_delivery(system, monkeypatch):
    adapter, client, _ = system
    client.online_users = {200}
    adapter.handle_event(message("handoff", "оператор"))
    attempts = []
    original = client.send_queued_message

    def timeout_after_delivery(peer_id, text, keyboard, random_id):
        attempts.append(random_id)
        original(peer_id, text, keyboard, random_id)
        if len(attempts) == 1:
            raise TimeoutError

    monkeypatch.setattr(client, "send_queued_message", timeout_after_delivery)
    adapter.handoff_notifier.flush()
    adapter.handoff_notifier.flush()
    adapter.handoff_notifier.flush()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert [item.peer_id for item in client.sent] == [100, 200]


def test_worker_rechecks_online_without_new_messages(system, monkeypatch):
    adapter, client, _ = system
    adapter.handle_event(callback("handoff", {"action": "operator"}))
    checked = Event()
    notified = Event()
    stop = Event()
    get_online = client.online_operators
    send = client.send_queued_message

    def online(ids):
        result = get_online(ids)
        checked.set()
        return result

    def send_and_signal(*args):
        send(*args)
        notified.set()

    monkeypatch.setattr(client, "online_operators", online)
    monkeypatch.setattr(client, "send_queued_message", send_and_signal)
    worker = Thread(target=adapter.handoff_notifier.run, args=(stop, 0.02), daemon=True)
    worker.start()
    try:
        assert checked.wait(3)
        assert not notified.is_set()
        client.online_users = {200}
        assert notified.wait(3)
        assert client.sent[-1].peer_id == 200
    finally:
        stop.set()
        adapter.handoff_notifier.ready.set()
        worker.join(timeout=3)


def test_online_lookup_uses_positive_status_only(monkeypatch):
    client = RealVKClient("", "5.199")

    def call(method, params):
        assert method == "users.get"
        assert params == {"user_ids": "200,201,202", "fields": "online"}
        return {"response": [{"id": 200, "online": 1}, {"id": 201}, {"id": 202, "online": 0}, {"id": 999, "online": 1}]}

    monkeypatch.setattr(client, "_call", call)
    assert client.online_operators({200, 201, 202}) == {200}


def test_missing_api_statuses_leave_pending_handoffs(system, monkeypatch):
    adapter, client, _ = system
    adapter.handle_event(message("handoff", "оператор"))

    def fail(_):
        raise TemporaryVKError("VK unavailable")

    monkeypatch.setattr(client, "online_operators", fail)
    adapter.handoff_notifier.flush()
    assert [item.peer_id for item in client.sent] == [100]
    with closing(adapter.connection_factory()) as db:
        assert db.execute("SELECT user_id FROM operator_handoffs").fetchone()[0] == 100


def test_operator_file_supports_bom_comments_and_rejects_invalid_values(tmp_path):
    operators = tmp_path / "operators.txt"
    operators.write_text("# Operators\n200\n201 # reserve\n200\n", encoding="utf-8-sig")
    assert read_operator_ids(str(operators)) == {200, 201}
    operators.write_text("200\n2000000001", encoding="utf-8")
    assert read_operator_ids(str(operators)) is None


def test_return_confirmation_survives_failed_send_and_restart(system, monkeypatch):
    adapter, client, _ = system
    client.online_users = {200}
    adapter.handle_event(callback("handoff", {"action": "operator"}))
    adapter.handoff_notifier.flush()
    close = action(client.sent[-1], 1)
    adapter.handle_event(callback("close", close, user=200))
    attempts = []
    original = client.send_queued_message

    def send(peer_id, text, keyboard, random_id):
        attempts.append(random_id)
        if len(attempts) == 1:
            raise TimeoutError
        original(peer_id, text, keyboard, random_id)

    monkeypatch.setattr(client, "send_queued_message", send)
    adapter.handoff_notifier.flush()
    assert [item.peer_id for item in client.sent] == [100, 200]
    restarted = VKAdapter(adapter.connection_factory, client, adapter.config)
    restarted.handoff_notifier.flush()
    restarted.handoff_notifier.flush()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert [item.peer_id for item in client.sent] == [100, 200, 100]


def test_group_message_does_not_create_private_operator_handoff(system):
    adapter, client, _ = system
    group = 2_000_000_001
    adapter.handle_event(callback("group-callback", {"action": "operator"}, peer=group))
    adapter.handle_event(message("group-message", "оператор", peer=group))
    assert "личном диалоге" in client.callbacks[-1]["text"]
    assert client.sent == []
    with closing(adapter.connection_factory()) as db:
        assert db.execute("SELECT COUNT(*) FROM operator_handoffs").fetchone()[0] == 0


def test_user_return_cancels_pending_notification(system):
    adapter, client, _ = system
    adapter.handle_event(callback("handoff", {"action": "operator"}))
    adapter.handle_event(callback("user-return", {"action": "bot"}))
    client.online_users = {200}
    adapter.handoff_notifier.flush()
    assert [item.peer_id for item in client.sent] == [100, 100]
