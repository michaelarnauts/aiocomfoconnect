"""Tests of the connection, the reconnects and the sensors against a fake bridge that speaks the real protocol."""

import asyncio
import socket

import pytest

from aiocomfoconnect import comfoconnect as comfoconnect_module
from aiocomfoconnect.bridge import Bridge
from aiocomfoconnect.const import ERRORS, ConnectionState, ProductId
from aiocomfoconnect.exceptions import (
    AioComfoConnectNotConnected,
    AioComfoConnectNotReachable,
    AioComfoConnectSessionClosed,
    AioComfoConnectTimeout,
    ComfoConnectBadRequest,
    ComfoConnectNotAllowed,
    ComfoConnectOtherSession,
    ComfoConnectRmiError,
    VentilationUnitNotFoundException,
)
from aiocomfoconnect.protobuf import zehnder_pb2
from tests.conftest import create_sensor
from tests.fake_bridge import BRIDGE_UUID, GO, LOCAL_UUID

GET_SPEED = bytes([0x83, 0x15, 0x01, 0x01])


async def assert_stays_disconnected(fake_bridge, client):
    """Check that the client is disconnected, and doesn't connect again by itself."""
    assert not client.is_connected()
    assert client._reconnect_task is None
    connections = fake_bridge.connections
    # Give a reconnect the time to happen. The back-off is 10 ms in tests.
    await asyncio.sleep(0.05)
    assert fake_bridge.connections == connections
    assert not client.is_connected()


async def roundtrip_raw(fake_bridge):  # pylint: disable=unused-argument
    """Give the client the time to handle what it received, without sending anything."""
    await asyncio.sleep(0.02)


async def roundtrip(client):
    """Wait until the client has processed everything the fake bridge sent before."""
    await client.cmd_time_request()


def test_reconnect_retry_delay_exponentially_increases_and_caps(monkeypatch):
    """Reconnect retries grow exponentially, add jitter, and never exceed the configured cap."""
    monkeypatch.setattr(comfoconnect_module, "RECONNECT_RETRY_DELAY", 5)
    monkeypatch.setattr(comfoconnect_module, "RECONNECT_MAX_RETRY_DELAY", 30)
    monkeypatch.setattr(comfoconnect_module, "RECONNECT_RETRY_JITTER", 0.2)
    monkeypatch.setattr(comfoconnect_module.random, "uniform", lambda *bounds: bounds[1])

    assert comfoconnect_module._reconnect_retry_delay(0) == 6
    assert comfoconnect_module._reconnect_retry_delay(1) == 12
    assert comfoconnect_module._reconnect_retry_delay(2) == 24
    assert comfoconnect_module._reconnect_retry_delay(3) == 30


class TestConnect:
    """Connecting and starting a session."""

    async def test_bridge_lifecycle(self, fake_bridge):
        """The Bridge connects, talks to the bridge and disconnects."""
        bridge = Bridge("127.0.0.1", BRIDGE_UUID)
        await bridge.connect(LOCAL_UUID)
        assert bridge.is_connected()
        # Connecting again while connected does nothing.
        await bridge.connect(LOCAL_UUID)

        await bridge.cmd_start_session(True)
        assert (await bridge.cmd_time_request()).currentTime == 1

        await bridge.disconnect()
        assert not bridge.is_connected()
        assert fake_bridge.connections == 1

    async def test_connect(self, fake_bridge, make_client):
        """connect() starts a session, finds the ventilation unit and keeps the connection up."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        assert client.is_connected()
        assert client.ventilation_node_id == 1
        assert client.bridge_node.node_id == 48
        assert [msg.takeover for msg in fake_bridge.received(GO.StartSessionRequestType)] == [False]
        assert len(fake_bridge.received(GO.CnNodeRequestType)) == 1
        assert not client._reconnect_task.done()

        # Connecting again while connected does nothing.
        await client.connect(LOCAL_UUID)
        assert fake_bridge.connections == 1

    async def test_connect_waits_for_session(self, fake_bridge, make_client):
        """connect() doesn't return before the bridge accepted the session."""
        fake_bridge.withhold = {GO.StartSessionRequestType}
        client = make_client()
        connect_task = asyncio.create_task(client.connect(LOCAL_UUID))

        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.StartSessionRequestType))
        await asyncio.sleep(0.01)
        assert not connect_task.done()

        fake_bridge.answer_pending()
        await connect_task
        assert client.is_connected()

    async def test_connect_discovers_ventilation_node(self, fake_bridge, make_client):
        """RMI requests go to the ventilation unit the bridge announced, which isn't always node 1."""
        fake_bridge.nodes = [(41, ProductId.COMFOAIRFLEXCONNECTIONBOARD, 1), (45, ProductId.COMFOAIRFLEX, 1)]
        fake_bridge.rmi_responses[GET_SPEED] = bytes.fromhex("0100000000ffffffffffffffff02")
        client = make_client()
        await client.connect(LOCAL_UUID)

        assert client.ventilation_node_id == 45
        assert client.bridge_node.node_id == 41
        assert await client.get_speed() == "medium"
        assert fake_bridge.received(GO.CnRmiRequestType)[0].nodeId == 45

    async def test_connect_announces_nodes(self, fake_bridge, make_client):
        """The node callback gets the nodes the bridge announces when the session starts."""
        announced = []
        client = make_client(node_callback=announced.append)
        await client.connect(LOCAL_UUID)
        await fake_bridge.wait_for(lambda: len(announced) == 2)

        assert [(node.node_id, node.product_id) for node in announced] == [(1, ProductId.COMFOAIRQ), (48, ProductId.ZEHNDERGATEWAY)]

    async def test_connect_without_bridge_node(self, fake_bridge, make_client):
        """connect() doesn't need the bridge to announce its own node."""
        fake_bridge.nodes = [(1, ProductId.COMFOAIRQ, 1)]
        client = make_client()
        await client.connect(LOCAL_UUID)

        assert client.is_connected()
        assert client.bridge_node is None

    async def test_connect_without_ventilation_unit(self, fake_bridge, make_client):
        """connect() fails when the bridge doesn't announce a ventilation unit, and doesn't retry."""
        fake_bridge.nodes = [(48, ProductId.ZEHNDERGATEWAY, 255)]
        client = make_client()

        with pytest.raises(VentilationUnitNotFoundException):
            await client.connect(LOCAL_UUID)

        assert client.ventilation_node_id is None
        await assert_stays_disconnected(fake_bridge, client)

    async def test_connect_timeout(self, fake_bridge, make_client):
        """connect() gives up after connect_timeout when the bridge doesn't answer, and stops retrying."""
        fake_bridge.silent = True
        client = make_client(connect_timeout=0.1)

        with pytest.raises(AioComfoConnectTimeout, match="Failed to connect within 0.1 seconds"):
            await client.connect(LOCAL_UUID)

        await assert_stays_disconnected(fake_bridge, client)

    @pytest.mark.parametrize(
        ("session_result", "error"),
        [(GO.NOT_ALLOWED, ComfoConnectNotAllowed), (GO.BAD_REQUEST, ComfoConnectBadRequest), (GO.OTHER_SESSION, ComfoConnectOtherSession)],
    )
    async def test_connect_error(self, fake_bridge, make_client, session_result, error):
        """connect() raises the error of the bridge right away, without retrying."""
        fake_bridge.session_result = session_result
        client = make_client()

        with pytest.raises(error):
            await client.connect(LOCAL_UUID)

        await assert_stays_disconnected(fake_bridge, client)

    async def test_connect_not_reachable(self, fake_bridge, make_client, monkeypatch):
        """connect() raises right away when nothing listens on the port, without retrying."""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            monkeypatch.setattr(Bridge, "PORT", sock.getsockname()[1])
        client = make_client()

        with pytest.raises(AioComfoConnectNotReachable):
            await client.connect(LOCAL_UUID)

        assert client._reconnect_task is None

    async def test_connect_cancelled(self, fake_bridge, make_client):
        """A cancelled connect() closes the connection and doesn't reconnect later."""
        fake_bridge.withhold = {GO.StartSessionRequestType}
        client = make_client()
        connect_task = asyncio.create_task(client.connect(LOCAL_UUID))
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.StartSessionRequestType))

        connect_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connect_task

        await assert_stays_disconnected(fake_bridge, client)

    async def test_disconnect_during_connect(self, fake_bridge, make_client):
        """disconnect() makes a connect() that is still busy fail right away, and nothing reconnects."""
        fake_bridge.withhold = {GO.StartSessionRequestType}
        client = make_client(connect_timeout=5)
        connect_task = asyncio.create_task(client.connect(LOCAL_UUID))
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.StartSessionRequestType))

        async with asyncio.timeout(1):
            await client.disconnect()
            with pytest.raises(AioComfoConnectNotConnected):
                await connect_task

        await assert_stays_disconnected(fake_bridge, client)

    async def test_concurrent_connect(self, fake_bridge, make_client):
        """A second connect() while the first is busy waits until the session is ready, and doesn't connect again."""
        fake_bridge.withhold = {GO.StartSessionRequestType}
        client = make_client()
        first = asyncio.create_task(client.connect(LOCAL_UUID))
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.StartSessionRequestType))
        second = asyncio.create_task(client.connect(LOCAL_UUID))
        await asyncio.sleep(0.01)
        assert not second.done()

        fake_bridge.answer_pending()
        await asyncio.gather(first, second)
        assert client.is_connected()
        assert fake_bridge.connections == 1


class TestReconnect:
    """Losing the connection and getting it back."""

    @pytest.mark.parametrize("lose_connection", ["drop", "close_session"])
    async def test_reconnect(self, fake_bridge, make_client, lose_connection):
        """The client reconnects and starts a new session every time the connection is lost."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        for connection in (2, 3):
            getattr(fake_bridge, lose_connection)()
            await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, connection))
            await fake_bridge.wait_for(lambda: client.connection_state == ConnectionState.CONNECTED)

        assert fake_bridge.connections == 3
        assert len(fake_bridge.received(GO.StartSessionRequestType)) == 3
        fake_bridge.rmi_responses[GET_SPEED] = bytes.fromhex("0100000000ffffffffffffffff01")
        assert await client.get_speed() == "low"

    @pytest.mark.parametrize(
        ("product_id", "mode"),
        [
            (ProductId.COMFOAIRQ, zehnder_pb2.CnNodeNotification.NODE_OFFLINE),
            (0, zehnder_pb2.CnNodeNotification.NODE_LEGACY),
        ],
    )
    async def test_ventilation_node_offline_is_rediscovered(self, fake_bridge, make_client, product_id, mode):
        """A lost ventilation node is rediscovered without reconnecting when it returns."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        fake_bridge.send_node(1, product_id, mode=mode)

        await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnNodeRequestType)) == 2)
        await fake_bridge.wait_for(lambda: client.ventilation_node_id == 1)

        assert fake_bridge.connections == 1
        assert client.connection_state == ConnectionState.CONNECTED

    async def test_reconnects_when_ventilation_node_cannot_be_rediscovered(self, fake_bridge, make_client):
        """A persistently missing ventilation node causes a reconnect attempt."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        fake_bridge.nodes = []

        fake_bridge.send_node(1, ProductId.COMFOAIRQ, mode=zehnder_pb2.CnNodeNotification.NODE_OFFLINE)
        await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnNodeRequestType)) == 2)
        await fake_bridge.wait_for(lambda: fake_bridge.connections >= 2)
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 2))

        fake_bridge.nodes = [(1, ProductId.COMFOAIRQ, 1), (48, ProductId.ZEHNDERGATEWAY, 255)]
        await fake_bridge.wait_for(lambda: client.connection_state == ConnectionState.CONNECTED)
        assert client.ventilation_node_id == 1

    async def test_commands_wait_for_session(self, fake_bridge, make_client):
        """While a reconnect is busy, a command fails as not connected, also when the new connection is already open."""
        fake_bridge.rmi_responses[GET_SPEED] = bytes.fromhex("0100000000ffffffffffffffff01")
        client = make_client()
        await client.connect(LOCAL_UUID)

        fake_bridge.withhold = {GO.CnNodeRequestType}
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 2))
        assert client.is_connected()
        with pytest.raises(AioComfoConnectNotConnected):
            await client.get_speed()

        fake_bridge.answer_pending()
        await fake_bridge.wait_for(lambda: client.connection_state == ConnectionState.CONNECTED)
        assert await client.get_speed() == "low"

    async def test_reconnect_retries(self, fake_bridge, make_client):
        """The client keeps trying when reconnecting fails."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        fake_bridge.session_result = GO.BAD_REQUEST
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.connections >= 3)
        fake_bridge.session_result = GO.OK
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, fake_bridge.connections))
        await fake_bridge.wait_for(client.is_connected)
        await roundtrip(client)

    async def test_heartbeat(self, fake_bridge, make_client):
        """With a heartbeat, the client asks the time while the connection is idle, and keeps the connection."""
        client = make_client(heartbeat_interval=0.02)
        await client.connect(LOCAL_UUID)

        await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnTimeRequestType)) >= 3)
        assert fake_bridge.connections == 1
        assert client.is_connected()

    async def test_heartbeat_reconnects_silent_bridge(self, fake_bridge, make_client):
        """When the bridge stops answering without closing the connection, the heartbeat closes it and the client reconnects."""
        client = make_client(heartbeat_interval=0.02)
        await client.connect(LOCAL_UUID)

        fake_bridge.silent = True
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnTimeRequestType, 1))
        fake_bridge.silent = False

        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 2))
        await fake_bridge.wait_for(client.is_connected)
        await roundtrip(client)
        assert fake_bridge.connections == 2

    async def test_heartbeat_while_sensors_push(self, fake_bridge, make_client):
        """The bridge closes a connection on which the client sent nothing for 90 seconds, even while it pushes sensor
        values. So the heartbeat also asks the time when the client sent nothing for a while."""
        client = make_client(heartbeat_interval=0.05)
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))

        async def push():
            while True:
                fake_bridge.push_sensor(276, bytes([42]))
                await asyncio.sleep(0.005)

        pusher = asyncio.create_task(push())
        try:
            await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnTimeRequestType)) >= 2)
        finally:
            pusher.cancel()
        assert fake_bridge.connections == 1

    async def test_no_heartbeat_while_busy(self, fake_bridge, make_client):
        """A client that sends requests and gets replies regularly sends no extra time requests."""
        client = make_client(heartbeat_interval=0.1)
        await client.connect(LOCAL_UUID)

        for _ in range(20):
            await client.cmd_rmi_request(b"\x01")
            await asyncio.sleep(0.01)

        assert not fake_bridge.received(GO.CnTimeRequestType)

    def test_heartbeat_by_default(self):
        """The heartbeat is on by default, every 30 seconds."""
        assert comfoconnect_module.ComfoConnect("127.0.0.1", BRIDGE_UUID).heartbeat_interval == 30

    async def test_no_heartbeat_with_none(self, fake_bridge, make_client):
        """With heartbeat_interval=None, the client doesn't send anything while the connection is idle."""
        client = make_client(heartbeat_interval=None)
        await client.connect(LOCAL_UUID)

        await asyncio.sleep(0.05)
        assert not fake_bridge.received(GO.CnTimeRequestType)

    async def test_disconnect(self, fake_bridge, make_client):
        """disconnect() closes the connection and stops reconnecting."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        await client.disconnect()

        await assert_stays_disconnected(fake_bridge, client)

        with pytest.raises(AioComfoConnectNotConnected):
            await client.get_speed()

    async def test_disconnect_when_not_connected(self, make_client):
        """disconnect() without a connection doesn't raise."""
        client = make_client()
        await client.disconnect()
        assert not client.is_connected()

    async def test_cancelled_disconnect(self, fake_bridge, make_client):
        """A cancelled disconnect() raises CancelledError, and the connection is still closed."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        disconnect_task = asyncio.create_task(client.disconnect())
        await asyncio.sleep(0)
        disconnect_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disconnect_task

        await fake_bridge.wait_for(lambda: not client.is_connected())
        await asyncio.sleep(0.05)
        assert fake_bridge.connections == 1

    async def test_sensors_resubscribed_after_reconnect(self, fake_bridge, make_client):
        """The sensors are subscribed again on the new session."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))
        await client.register_sensor(create_sensor(sensor_id=277, sensor_type=2))

        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnRpdoRequestType, 2)) == 2)

        assert [(msg.pdid, msg.type) for msg in fake_bridge.received(GO.CnRpdoRequestType, 2)] == [(276, 1), (277, 2)]

    async def test_timed_out_sensor_resubscription_retries_and_exposes_remaining_error(self, fake_bridge, make_client, monkeypatch):
        """A timed-out resubscription is retried once and persistent failures remain observable."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))
        original_cmd_rpdo_request = client.cmd_rpdo_request
        attempts = 0

        async def timeout_sensor_resubscription(pdid, pdo_type=1, zone=1, timeout=None):
            nonlocal attempts
            if pdid == 276 and fake_bridge.connections == 2:
                attempts += 1
                raise AioComfoConnectTimeout("simulated subscription timeout")
            return await original_cmd_rpdo_request(pdid, pdo_type, zone, timeout)

        monkeypatch.setattr(client, "cmd_rpdo_request", timeout_sensor_resubscription)
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: attempts == 2)
        await fake_bridge.wait_for(lambda: client.connection_state == ConnectionState.CONNECTED)

        assert client.sensor_subscription_errors == {276: "simulated subscription timeout"}

        monkeypatch.setattr(client, "cmd_rpdo_request", original_cmd_rpdo_request)
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 3))
        await fake_bridge.wait_for(lambda: client.connection_state == ConnectionState.CONNECTED)
        assert client.sensor_subscription_errors == {}

    async def test_failing_sensor_does_not_block_session(self, fake_bridge, make_client):
        """A sensor the bridge rejects after a reconnect doesn't stop the other sensors or the session."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))
        await client.register_sensor(create_sensor(sensor_id=277))

        fake_bridge.rpdo_results[276] = GO.BAD_REQUEST
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnRpdoRequestType, 2)) == 2)
        await fake_bridge.wait_for(client.is_connected)
        await roundtrip(client)

        assert set(client._sensors) == {276, 277}

    async def test_refused_resubscription_after_reconnect(self, fake_bridge, make_client, caplog):
        """A subscription that a resumed session refuses with NOT_ALLOWED after a reconnect keeps the sensor, without a warning."""
        states = []
        client = make_client(connection_state_callback=states.append)
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))

        fake_bridge.rpdo_results[276] = GO.NOT_ALLOWED
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: len(states) == 3)

        assert 276 in client._sensors
        assert fake_bridge.connections == 2
        assert not [record for record in caplog.records if record.levelname == "WARNING" and "subscribe" in record.getMessage()]

    async def test_register_sensor_while_resubscribing(self, fake_bridge, make_client):
        """Registering a sensor while the sensors are subscribed again doesn't break the session."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))

        fake_bridge.withhold = {GO.CnRpdoRequestType}
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnRpdoRequestType, 2))
        register_task = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=277)))
        await fake_bridge.wait_for(lambda: len(fake_bridge.received(GO.CnRpdoRequestType, 2)) == 2)

        fake_bridge.withhold = set()
        fake_bridge.answer_pending()
        await register_task
        await asyncio.sleep(0.05)  # The reconnect loop would fail and reconnect by now if the new sensor broke it.

        assert set(client._sensors) == {276, 277}
        assert client.is_connected()
        assert fake_bridge.connections == 2


class TestOtherApps:
    """Sharing the bridge with another app, like the official app."""

    async def test_session_closed_by_bridge(self, fake_bridge, make_client, monkeypatch):
        """When the bridge closes the session (another app took it over), the client waits longer before it reconnects."""
        monkeypatch.setattr(comfoconnect_module, "RECONNECT_SESSION_CLOSED_DELAY", 0.2)
        client = make_client()
        await client.connect(LOCAL_UUID)
        read_task = client._read_task

        fake_bridge.close_session()
        await asyncio.wait([read_task], timeout=1)
        assert isinstance(read_task.exception(), AioComfoConnectSessionClosed)
        await asyncio.sleep(0.1)
        assert fake_bridge.connections == 1

        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 2))
        await fake_bridge.wait_for(client.is_connected)

    async def test_other_session(self, fake_bridge, make_client, monkeypatch):
        """While another app has the only session (old firmware), the client waits longer between attempts."""
        monkeypatch.setattr(comfoconnect_module, "RECONNECT_SESSION_CLOSED_DELAY", 0.2)
        client = make_client()
        await client.connect(LOCAL_UUID)

        fake_bridge.session_result = GO.OTHER_SESSION
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.StartSessionRequestType, 2))
        await asyncio.sleep(0.1)
        assert fake_bridge.connections == 2

        fake_bridge.session_result = GO.OK
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 3))
        await fake_bridge.wait_for(client.is_connected)
        assert [msg.takeover for msg in fake_bridge.received(GO.StartSessionRequestType)] == [False, False, False]


class TestConnectionState:
    """Reporting the state of the session to the connection state callback."""

    async def test_connection_state(self, fake_bridge, make_client):
        """The callback hears when the session is up, when it is lost and when it is back, and after disconnect()."""
        states = []
        client = make_client(connection_state_callback=states.append)
        assert client.connection_state == ConnectionState.DISCONNECTED

        await client.connect(LOCAL_UUID)
        assert states == [ConnectionState.CONNECTED]
        assert client.connection_state == ConnectionState.CONNECTED

        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.CONNECTED]
        assert client.is_connected()

        await client.disconnect()
        assert states[-1] == ConnectionState.DISCONNECTED
        assert client.connection_state == ConnectionState.DISCONNECTED

    async def test_not_allowed(self, fake_bridge, make_client):
        """When the bridge doesn't allow the session anymore, the client reports it and stops reconnecting."""
        states = []
        client = make_client(connection_state_callback=states.append)
        await client.connect(LOCAL_UUID)

        fake_bridge.session_result = GO.NOT_ALLOWED
        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.NOT_ALLOWED]
        assert client.connection_state == ConnectionState.NOT_ALLOWED

        await asyncio.sleep(0.05)
        assert fake_bridge.connections == 2
        assert not client.is_connected()

    async def test_lost_session_reconnects(self, fake_bridge, make_client):
        """When the bridge answers NOT_ALLOWED on an established session, the request fails and the client starts a new session."""
        states = []
        client = make_client(connection_state_callback=states.append)
        await client.connect(LOCAL_UUID)

        fake_bridge.lost_sessions = {1}
        with pytest.raises(ComfoConnectNotAllowed):
            await client.cmd_rmi_request(b"\x01")

        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.CONNECTED]
        assert fake_bridge.connections == 2
        await roundtrip(client)

    async def test_lost_session_not_allowed(self, fake_bridge, make_client):
        """When the new session is refused as well, the client reports NOT_ALLOWED and stops reconnecting."""
        states = []
        client = make_client(connection_state_callback=states.append)
        await client.connect(LOCAL_UUID)

        fake_bridge.lost_sessions = {1}
        fake_bridge.session_result = GO.NOT_ALLOWED
        with pytest.raises(ComfoConnectNotAllowed):
            await client.cmd_rmi_request(b"\x01")

        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.NOT_ALLOWED]
        await asyncio.sleep(0.05)
        assert fake_bridge.connections == 2
        assert not client.is_connected()

    async def test_lost_session_heartbeat(self, fake_bridge, make_client):
        """The heartbeat on an idle connection notices the lost session too, and the client starts a new session."""
        states = []
        client = make_client(connection_state_callback=states.append, heartbeat_interval=0.02)
        await client.connect(LOCAL_UUID)

        fake_bridge.lost_sessions = {1}
        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.CONNECTED]
        assert fake_bridge.connections == 2
        await roundtrip(client)

    async def test_refused_subscription_keeps_session(self, fake_bridge, make_client):
        """A NOT_ALLOWED on a subscription only refuses that subscription: the session stays and the sensor is kept."""
        states = []
        values = []
        client = make_client(connection_state_callback=states.append, sensor_callback=lambda sensor, value: values.append(value))
        await client.connect(LOCAL_UUID)

        fake_bridge.rpdo_results[56] = GO.NOT_ALLOWED
        await client.register_sensor(create_sensor(sensor_id=56))
        assert 56 in client._sensors

        # The bridge still sends the values of the sensor, e.g. for a resumed session that already had it.
        fake_bridge.push_sensor(56, bytes([1]))
        await roundtrip(client)
        assert values == [1]

        await asyncio.sleep(0.05)
        assert states == [ConnectionState.CONNECTED]
        assert fake_bridge.connections == 1

    async def test_subscription_other_session(self, fake_bridge, make_client):
        """An OTHER_SESSION on a subscription still means the session is gone: the client starts a new session."""
        states = []
        client = make_client(connection_state_callback=states.append)
        await client.connect(LOCAL_UUID)

        fake_bridge.rpdo_results[276] = GO.OTHER_SESSION
        with pytest.raises(ComfoConnectOtherSession):
            await client.register_sensor(create_sensor(sensor_id=276))

        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.CONNECTED]
        assert fake_bridge.connections == 2

    async def test_refused_unsubscription_keeps_session(self, fake_bridge, make_client):
        """A NOT_ALLOWED when unsubscribing raises, and keeps the session."""
        states = []
        client = make_client(connection_state_callback=states.append)
        await client.connect(LOCAL_UUID)
        sensor = create_sensor(sensor_id=276)
        await client.register_sensor(sensor)

        fake_bridge.rpdo_results[276] = GO.NOT_ALLOWED
        with pytest.raises(ComfoConnectNotAllowed):
            await client.deregister_sensor(sensor)

        await asyncio.sleep(0.05)
        assert states == [ConnectionState.CONNECTED]
        assert fake_bridge.connections == 1

    async def test_lost_session_refused_subscription(self, fake_bridge, make_client):
        """When the session is gone, a refused subscription keeps the sensor, and the new session subscribes to it."""
        states = []
        client = make_client(connection_state_callback=states.append, heartbeat_interval=0.2)
        await client.connect(LOCAL_UUID)

        fake_bridge.lost_sessions = {1}
        await client.register_sensor(create_sensor(sensor_id=276))
        # The refused subscription itself doesn't close the connection: the heartbeat does.
        await roundtrip_raw(fake_bridge)
        assert states == [ConnectionState.CONNECTED]
        assert 276 in client._sensors

        await fake_bridge.wait_for(lambda: len(states) == 3)
        assert states == [ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, ConnectionState.CONNECTED]
        assert [msg.pdid for msg in fake_bridge.received(GO.CnRpdoRequestType, 2)] == [276]

    async def test_failed_connect(self, fake_bridge, make_client):
        """A connect() that fails raises its error, and doesn't call the callback."""
        fake_bridge.session_result = GO.NOT_ALLOWED
        states = []
        client = make_client(connection_state_callback=states.append)

        with pytest.raises(ComfoConnectNotAllowed):
            await client.connect(LOCAL_UUID)

        assert states == []
        assert client.connection_state == ConnectionState.DISCONNECTED

    async def test_callback_error(self, fake_bridge, make_client, caplog):
        """A callback that raises is logged, and doesn't stop connect() or the reconnect loop."""

        def callback(state):
            raise RuntimeError(f"boom {state}")

        client = make_client(connection_state_callback=callback)
        await client.connect(LOCAL_UUID)

        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnNodeRequestType, 2))
        await fake_bridge.wait_for(client.is_connected)
        await roundtrip(client)
        assert client.connection_state == ConnectionState.CONNECTED
        assert "boom disconnected" in caplog.text


class TestSensors:
    """Subscribing to sensors and receiving their values."""

    async def test_register_and_deregister_sensor(self, fake_bridge, make_client):
        """A sensor is subscribed with its type, and unsubscribed with a timeout of 0."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        sensor = create_sensor(sensor_id=276, sensor_type=1)

        await client.register_sensor(sensor)
        assert client._sensors == {276: sensor}

        await client.deregister_sensor(sensor)
        assert client._sensors == {}
        assert 276 not in client._sensors_values

        subscribe, unsubscribe = fake_bridge.received(GO.CnRpdoRequestType)
        assert (subscribe.pdid, subscribe.type, subscribe.HasField("timeout")) == (276, 1, False)
        assert (unsubscribe.pdid, unsubscribe.type, unsubscribe.timeout) == (276, 1, 0)

    async def test_register_sensor_rejected(self, fake_bridge, make_client):
        """A sensor the bridge rejects is not kept, so it isn't subscribed again on every reconnect."""
        fake_bridge.rpdo_results[276] = GO.BAD_REQUEST
        client = make_client(sensor_delay=5)
        await client.connect(LOCAL_UUID)

        with pytest.raises(ComfoConnectBadRequest):
            await client.register_sensor(create_sensor(sensor_id=276))

        assert 276 not in client._sensors
        assert 276 not in client._sensors_values
        assert 276 not in client._sensor_holds

    async def test_register_sensor_twice(self, fake_bridge, make_client):
        """A sensor that is already registered isn't subscribed again, and its latest value goes to the callback at once."""
        values = []
        client = make_client(sensor_callback=lambda sensor, value: values.append((sensor.name, value)))
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=56, name="first"))
        fake_bridge.push_sensor(56, bytes([1]))
        await roundtrip(client)

        await client.register_sensor(create_sensor(sensor_id=56, name="second"))

        assert [msg.pdid for msg in fake_bridge.received(GO.CnRpdoRequestType)] == [56]
        assert values == [("first", 1), ("second", 1)]

    async def test_register_sensor_twice_without_value(self, fake_bridge, make_client):
        """A second registration before the sensor has a value emits nothing, and the value comes once, when it arrives."""
        values = []
        client = make_client(sensor_callback=lambda sensor, value: values.append(value), sensor_delay=0.3)
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=56))
        fake_bridge.push_sensor(56, bytes([0]))
        await roundtrip(client)

        # Still held: the second registration doesn't restart the hold or emit the held value.
        await client.register_sensor(create_sensor(sensor_id=56))
        assert not values
        assert client._sensors_values[56] == 0

        await fake_bridge.wait_for(lambda: values)
        await asyncio.sleep(0.05)
        assert values == [0]
        assert len(fake_bridge.received(GO.CnRpdoRequestType)) == 1

    async def test_register_same_sensor_concurrently(self, fake_bridge, make_client):
        """A second registration while the first subscription waits for the bridge waits for it, and sends nothing."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        fake_bridge.withhold = {GO.CnRpdoRequestType}

        first = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=56)))
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnRpdoRequestType))
        second = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=56)))
        await asyncio.sleep(0.02)
        assert not second.done()

        fake_bridge.withhold = set()
        fake_bridge.answer_pending()
        await asyncio.gather(first, second)

        assert 56 in client._sensors
        assert len(fake_bridge.received(GO.CnRpdoRequestType)) == 1

    async def test_register_same_sensor_concurrently_first_fails(self, fake_bridge, make_client):
        """When the first subscription fails, a registration that waited for it subscribes itself."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        fake_bridge.withhold = {GO.CnRpdoRequestType}
        fake_bridge.rpdo_results[56] = GO.BAD_REQUEST

        first = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=56)))
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnRpdoRequestType))
        second = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=56)))
        await asyncio.sleep(0.02)

        fake_bridge.withhold = set()
        fake_bridge.answer_pending()
        del fake_bridge.rpdo_results[56]
        with pytest.raises(ComfoConnectBadRequest):
            await first
        await second

        assert 56 in client._sensors
        assert len(fake_bridge.received(GO.CnRpdoRequestType)) == 2

    async def test_cancelled_registration_while_waiting(self, fake_bridge, make_client):
        """Cancelling a registration that waits for another one doesn't affect the other one."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        fake_bridge.withhold = {GO.CnRpdoRequestType}

        first = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=56)))
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnRpdoRequestType))
        second = asyncio.create_task(client.register_sensor(create_sensor(sensor_id=56)))
        await asyncio.sleep(0.02)
        second.cancel()

        fake_bridge.withhold = set()
        fake_bridge.answer_pending()
        await first
        assert second.cancelled()
        assert 56 in client._sensors

    async def test_register_sensors_concurrently(self, fake_bridge, make_client):
        """Many sensors can be subscribed at the same time."""
        client = make_client()
        await client.connect(LOCAL_UUID)

        await asyncio.gather(*[client.register_sensor(create_sensor(sensor_id=i)) for i in range(10)])

        assert len(client._sensors) == 10
        assert sorted(msg.pdid for msg in fake_bridge.received(GO.CnRpdoRequestType)) == list(range(10))

    async def test_sensor_values(self, fake_bridge, make_client):
        """Sensor values from the bridge reach the callback, converted by the value_fn of the sensor."""
        values = []
        client = make_client(sensor_callback=lambda sensor, value: values.append((sensor.id, value)))
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))
        await client.register_sensor(create_sensor(sensor_id=277, sensor_type=2, value_fn=lambda value: value / 10))

        fake_bridge.push_sensor(276, bytes([42]))
        fake_bridge.push_sensor(277, (215).to_bytes(2, "little"))
        await roundtrip(client)

        assert values == [(276, 42), (277, 21.5)]

    async def test_sensor_values_property(self, fake_bridge, make_client):
        """sensor_values has the latest value of every subscribed sensor, converted, also without a sensor callback."""
        client = make_client()
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))
        await client.register_sensor(create_sensor(sensor_id=277, sensor_type=2, value_fn=lambda value: value / 10))
        await client.register_sensor(create_sensor(sensor_id=278))

        fake_bridge.push_sensor(276, bytes([42]))
        fake_bridge.push_sensor(277, (215).to_bytes(2, "little"))
        await roundtrip(client)

        assert client.sensor_values == {276: 42, 277: 21.5, 278: None}

    async def test_sensor_hold(self, fake_bridge, make_client):
        """The zero value the bridge sends right after subscribing is held back, and emitted when the hold expires."""
        values = []
        client = make_client(sensor_callback=lambda sensor, value: values.append(value), sensor_delay=0.05)
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))

        fake_bridge.push_sensor(276, bytes([0]))
        await roundtrip(client)
        assert not values

        await fake_bridge.wait_for(lambda: values)
        assert values == [0]

    async def test_sensor_hold_released_on_valid_value(self, fake_bridge, make_client):
        """A non-zero value ends the hold right away, and the expired hold doesn't emit the value again."""
        values = []
        client = make_client(sensor_callback=lambda sensor, value: values.append(value), sensor_delay=0.1)
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))

        fake_bridge.push_sensor(276, bytes([0]))
        fake_bridge.push_sensor(276, bytes([69]))
        fake_bridge.push_sensor(276, bytes([0]))
        await roundtrip(client)
        assert values == [69, 0]
        assert 276 not in client._sensor_holds

        await asyncio.sleep(0.15)
        assert values == [69, 0]

    async def test_sensor_hold_after_reconnect(self, fake_bridge, make_client):
        """The sensors are held again after a reconnect, since the bridge sends zero values for the new subscription."""
        values = []
        client = make_client(sensor_callback=lambda sensor, value: values.append(value), sensor_delay=5)
        await client.connect(LOCAL_UUID)
        await client.register_sensor(create_sensor(sensor_id=276))
        fake_bridge.push_sensor(276, bytes([69]))
        await roundtrip(client)
        assert values == [69]

        fake_bridge.drop()
        await fake_bridge.wait_for(lambda: fake_bridge.received(GO.CnRpdoRequestType, 2))
        await fake_bridge.wait_for(client.is_connected)

        fake_bridge.push_sensor(276, bytes([0]))
        fake_bridge.push_sensor(276, bytes([70]))
        await roundtrip(client)
        assert values == [69, 70]

    async def test_alarm(self, fake_bridge, make_client):
        """An alarm of the ventilation unit reaches the callback with its error messages."""
        alarms = []
        client = make_client(alarm_callback=lambda node_id, errors: alarms.append((node_id, errors)))
        await client.connect(LOCAL_UUID)

        fake_bridge.push_alarm(1, b"\x00\x00\x00\x00\x00\x00\x10\x00")  # Bit 52
        await roundtrip(client)

        assert alarms == [(1, {52: ERRORS[52]})]


class TestRmi:
    """RMI requests over the wire."""

    async def test_rmi_error(self, fake_bridge, make_client):
        """An RMI error of the unit is raised to the caller, and the session stays up."""
        fake_bridge.rmi_responses[GET_SPEED] = GO.RMI_ERROR
        client = make_client()
        await client.connect(LOCAL_UUID)

        with pytest.raises(ComfoConnectRmiError):
            await client.get_speed()

        assert client.is_connected()
        assert fake_bridge.rmi_requests == [GET_SPEED]
