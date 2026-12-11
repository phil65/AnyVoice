"""Tests for TTSStream and audio sinks (no network or audio device needed)."""

from typing import TYPE_CHECKING, Any, ClassVar
import wave

import pytest

from anyvoice import CallbackSink, FileSink, TTSProvider, TTSSession, TTSStream


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


class FakeSession(TTSSession):
    """Session that returns the encoded text as "audio"."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        self.texts.append(text)
        yield text.encode()


class FakeProvider(TTSProvider):
    def session(self, **config: Any) -> FakeSession:
        return FakeSession()


@pytest.mark.parametrize("mode", ["sync_sentence", "sync_run"])
async def test_stream_buffers_sentences(mode: Any) -> None:
    session = FakeProvider().session()
    chunks: list[bytes] = []
    async with TTSStream(session, sink=CallbackSink(chunks.append), mode=mode) as tts:
        await tts.feed("Hello there, this is ")
        await tts.feed("the first sentence. And a")
        await tts.feed(" trailing part")
    assert session.texts == ["Hello there, this is the first sentence.", "And a trailing part"]
    assert b"".join(chunks) == b"".join(t.encode() for t in session.texts)


async def test_short_text_is_not_split() -> None:
    session = FakeSession()
    chunks: list[bytes] = []
    async with TTSStream(session, sink=CallbackSink(chunks.append)) as tts:
        await tts.feed("Hi. Ok.")
    assert session.texts == ["Hi. Ok."]


async def test_feed_outside_context_raises() -> None:
    tts = TTSStream(FakeSession(), sink=CallbackSink(lambda _: None))
    with pytest.raises(RuntimeError):
        await tts.feed("text")


async def test_cancel_clears_buffer() -> None:
    session = FakeSession()
    async with TTSStream(session, sink=CallbackSink(lambda _: None)) as tts:
        await tts.feed("pending text without terminator")
        await tts.cancel()
    assert session.texts == []


async def test_callback_sink_async_callbacks() -> None:
    received: list[bytes] = []
    closed = False

    async def on_chunk(chunk: bytes) -> None:
        received.append(chunk)

    async def on_close() -> None:
        nonlocal closed
        closed = True

    async with CallbackSink(on_chunk, on_close=on_close) as sink:
        await sink.write(b"abc")
        await sink.write(b"")
    assert received == [b"abc"]
    assert closed


async def test_file_sink_writes_wav(tmp_path: Path) -> None:
    path = tmp_path / "out.wav"
    pcm = b"\x00\x01" * 100
    async with FileSink(path, sample_rate=16000) as sink:
        await sink.write(pcm)
    with wave.open(str(path), "rb") as wf:
        assert wf.getframerate() == 16000  # noqa: PLR2004
        assert wf.getnchannels() == 1
        assert wf.readframes(wf.getnframes()) == pcm


class SlowSession(TTSSession):
    """Session taking `delay` seconds per sentence; records calls after close."""

    def __init__(self, delay: float = 0.05, fail_on: str | None = None) -> None:
        self.delay = delay
        self.fail_on = fail_on
        self.texts: list[str] = []
        self.closed = False
        self.calls_after_close = 0

    async def __aexit__(self, *args: object) -> None:
        self.closed = True

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        import asyncio

        if self.closed:
            self.calls_after_close += 1
        await asyncio.sleep(self.delay)
        if self.fail_on is not None and self.fail_on in text:
            msg = f"synthesis failed: {text}"
            raise RuntimeError(msg)
        self.texts.append(text)
        yield text.encode()


class RecordingSink(CallbackSink):
    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.closed = False
        self.writes_after_close = 0
        super().__init__(self._on_chunk)

    def _on_chunk(self, chunk: bytes) -> None:
        if self.closed:
            self.writes_after_close += 1
        self.chunks.append(chunk)

    async def __aexit__(self, *args: object) -> None:
        self.closed = True


def _worker_tasks() -> list[Any]:
    import asyncio

    return [
        t for t in asyncio.all_tasks() if "_synthesis_worker" in repr(t.get_coro()) and not t.done()
    ]


@pytest.mark.parametrize("mode", ["async_queue"])
async def test_async_modes_close_resources_after_the_worker(mode: Any) -> None:
    session = SlowSession()
    sink = RecordingSink()
    tts = TTSStream(session, sink=sink, mode=mode, min_text_length=0)
    async with tts:
        await tts.feed("One. Two. Three.")
        await tts.feed(" Four.")
    # exit doesn't wait, but nothing runs on closed resources
    await tts.wait_closed()
    assert session.calls_after_close == 0
    assert sink.writes_after_close == 0
    assert session.texts == ["One. Two. Three.", "Four."]
    assert session.closed
    assert sink.closed
    assert _worker_tasks() == []


async def test_cancel_inside_context_drops_pending_audio() -> None:
    import asyncio
    import time

    session = SlowSession(delay=0.2)
    sink = RecordingSink()
    started = asyncio.Event()

    async def run() -> None:
        async with TTSStream(session, sink=sink, min_text_length=0) as tts:
            for i in range(10):
                await tts.feed(f"Sentence {i}.")
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(run())
    await started.wait()
    t0 = time.perf_counter()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.perf_counter() - t0 < 0.5  # noqa: PLR2004
    assert session.closed
    assert sink.closed
    assert len(session.texts) < 10  # noqa: PLR2004
    assert _worker_tasks() == []


async def test_error_inside_context_drops_pending_audio() -> None:
    session = SlowSession(delay=0.05)
    sink = RecordingSink()

    async def run() -> None:
        async with TTSStream(session, sink=sink, min_text_length=0) as tts:
            for i in range(10):
                await tts.feed(f"Sentence {i}.")
            raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await run()
    assert len(session.texts) < 3  # noqa: PLR2004
    assert session.closed


async def test_worker_error_is_raised_from_feed() -> None:
    import asyncio

    session = SlowSession(delay=0.01, fail_on="bad")
    sink = RecordingSink()

    async def run() -> None:
        async with TTSStream(session, sink=sink, min_text_length=0) as tts:
            await tts.feed("A bad sentence.")
            await asyncio.sleep(0.05)
            await tts.feed("Next sentence.")

    with pytest.raises(RuntimeError, match="synthesis failed"):
        await run()
    assert session.texts == []
    assert session.closed
    assert sink.closed


async def test_worker_error_is_raised_from_exit() -> None:
    session = SlowSession(delay=0.01, fail_on="bad")
    with pytest.raises(RuntimeError, match="synthesis failed"):
        async with TTSStream(session, sink=RecordingSink(), min_text_length=0) as tts:
            await tts.feed("A bad sentence.")


async def test_session_closed_when_sink_fails_to_open() -> None:
    class BrokenSink(RecordingSink):
        async def __aenter__(self) -> Any:
            raise OSError("no audio device")

    session = SlowSession()
    with pytest.raises(OSError, match="no audio device"):
        async with TTSStream(session, sink=BrokenSink()):
            pass
    assert session.closed


async def test_sink_closed_when_session_exit_fails() -> None:
    class BrokenExitSession(SlowSession):
        async def __aexit__(self, *args: object) -> None:
            raise RuntimeError("close failed")

    sink = RecordingSink()
    with pytest.raises(RuntimeError, match="close failed"):
        async with TTSStream(BrokenExitSession(), sink=sink):
            pass
    assert sink.closed


async def test_edge_decodes_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import threading
    import types

    from anyvoice.providers.edge import EdgeTTSSession

    decode_threads: list[threading.Thread] = []

    class Communicate:
        def __init__(self, text: str, **_: Any) -> None:
            pass

        async def stream(self) -> AsyncIterator[dict[str, Any]]:
            yield {"type": "audio", "data": b"mp3"}

    def decode(data: bytes, **_: Any) -> Any:
        decode_threads.append(threading.current_thread())
        samples = types.SimpleNamespace(tobytes=lambda: b"pcm")
        return types.SimpleNamespace(samples=samples)

    edge_tts = types.SimpleNamespace(Communicate=Communicate)
    miniaudio = types.SimpleNamespace(decode=decode, SampleFormat=types.SimpleNamespace(SIGNED16=1))
    monkeypatch.setitem(sys.modules, "edge_tts", edge_tts)
    monkeypatch.setitem(sys.modules, "miniaudio", miniaudio)
    chunks = [c async for c in EdgeTTSSession().synthesize("Hello.")]
    assert chunks == [b"pcm"]
    assert decode_threads
    assert decode_threads[0] is not threading.main_thread()


class _FakeOpenAI:
    instances: list[_FakeOpenAI] = []  # noqa: RUF012

    def __init__(self, **kwargs: Any) -> None:
        self.closed = False
        _FakeOpenAI.instances.append(self)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_openai(monkeypatch: pytest.MonkeyPatch) -> type[_FakeOpenAI]:
    import openai

    _FakeOpenAI.instances = []
    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeOpenAI)
    return _FakeOpenAI


async def test_openai_session_closes_its_own_client(fake_openai: type[_FakeOpenAI]) -> None:
    from anyvoice import OpenAITTSProvider

    session = OpenAITTSProvider(api_key="x").session()
    async with session:
        session._get_client()  # created on first use
    assert len(fake_openai.instances) == 1
    assert fake_openai.instances[0].closed


async def test_openai_provider_client_shared_and_closed(
    fake_openai: type[_FakeOpenAI],
) -> None:
    from anyvoice import OpenAITTSProvider

    provider = OpenAITTSProvider(api_key="x")
    async with provider:
        for _ in range(2):
            async with provider.session() as session:
                session._get_client()
        assert len(fake_openai.instances) == 1
        assert not fake_openai.instances[0].closed  # sessions don't close the shared one
    assert fake_openai.instances[0].closed


class _FakeRawOutputStream:
    """Stands in for sounddevice.RawOutputStream (int16): rejects partial frames like it."""

    instances: ClassVar[list[_FakeRawOutputStream]] = []

    def __init__(self, *, samplerate: int, channels: int, dtype: str) -> None:
        self.samplerate = samplerate
        self.channels = channels
        self.data = bytearray()
        _FakeRawOutputStream.instances.append(self)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass

    def write(self, data: bytes) -> bool:
        if len(data) % (2 * self.channels):
            msg = "len(data) not divisible by samplesize"
            raise ValueError(msg)
        self.data.extend(data)
        return False


@pytest.fixture
def fake_sounddevice(monkeypatch: pytest.MonkeyPatch) -> type[_FakeRawOutputStream]:
    import sys
    import types

    module = types.ModuleType("sounddevice")
    module.RawOutputStream = _FakeRawOutputStream  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", module)
    _FakeRawOutputStream.instances = []
    return _FakeRawOutputStream


async def test_default_sink_plays_at_the_session_sample_rate(
    fake_sounddevice: type[_FakeRawOutputStream],
) -> None:
    """The default sink plays at the rate of the session's audio.

    Failed before the fix: it always opened at 24 kHz, so audio of a session with
    another rate (Edge `sample_rate=16000`) played at the wrong speed.
    """
    from anyvoice import EdgeTTSProvider

    session = EdgeTTSProvider().session(sample_rate=16000)
    assert session.sample_rate == 16000  # noqa: PLR2004
    async with TTSStream(session):
        pass
    assert fake_sounddevice.instances[0].samplerate == 16000  # noqa: PLR2004
    assert FakeSession().sample_rate == 24000  # noqa: PLR2004


@pytest.mark.parametrize("channels", [1, 2])
async def test_sound_device_sink_writes_whole_frames(
    fake_sounddevice: type[_FakeRawOutputStream], channels: int
) -> None:
    """Chunks need not end on a frame boundary (e.g. OpenAI with an odd chunk_size).

    Failed before the fix: sounddevice raised ValueError for a partial frame.
    """
    from anyvoice import SoundDeviceSink

    async with SoundDeviceSink(channels=channels) as sink:
        for chunk in (b"\x01\x02\x03", b"\x04\x05", b"\x06\x07\x08\x09"):
            await sink.write(chunk)
    written = bytes(fake_sounddevice.instances[0].data)
    frame = 2 * channels
    expected = b"\x01\x02\x03\x04\x05\x06\x07\x08\x09"
    assert written == expected[: len(expected) // frame * frame]


class StubbornSession(TTSSession):
    """Takes long per sentence; optionally also a while to stop when cancelled."""

    def __init__(self, *, stop_delay: float = 0.0) -> None:
        self.stop_delay = stop_delay

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        import asyncio

        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(self.stop_delay)
            raise
        yield text.encode()


async def test_cancel_while_the_exit_waits_does_not_cancel_the_waiter() -> None:
    """cancel() from another task while `sync_run` waits at the exit (barge-in).

    Failed before the fix: the context exit raised CancelledError in a task that
    was not cancelled.
    """
    import asyncio

    tts = TTSStream(StubbornSession(), sink=CallbackSink(lambda _: None))

    async def barge_in() -> None:
        await asyncio.sleep(0.05)
        await tts.cancel()

    stopper = asyncio.create_task(barge_in())
    async with tts:
        await tts.feed("A long enough first sentence here. ")
    await stopper


async def test_cancel_after_async_exit_lets_wait_closed_return() -> None:
    """Failed before the fix: wait_closed() raised CancelledError after cancel()."""
    import asyncio

    async with TTSStream(
        StubbornSession(), sink=CallbackSink(lambda _: None), mode="async_queue"
    ) as tts:
        await tts.feed("A long enough first sentence here. ")
    await asyncio.sleep(0.05)
    await tts.cancel()
    await asyncio.wait_for(tts.wait_closed(), 1)


async def test_cancel_does_not_swallow_the_callers_cancellation() -> None:
    """cancel() lets its caller be cancelled while it waits for the worker to stop.

    Failed before the fix: it suppressed every CancelledError there, its caller's
    own cancellation included.
    """
    import asyncio

    async with TTSStream(StubbornSession(stop_delay=0.2), sink=CallbackSink(lambda _: None)) as tts:
        await tts.feed("A long enough first sentence here. ")
        await asyncio.sleep(0.05)
        continued: list[bool] = []

        async def cancel_tts() -> None:
            await tts.cancel()
            continued.append(True)

        task = asyncio.create_task(cancel_tts())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not continued
