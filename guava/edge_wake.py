"""Edge wake-trigger loops: wakeword, custom wake, and button-press.

Each function runs a blocking loop on a daemon thread, waiting for its
trigger condition, then POSTing to the edge server's trigger-local-call
endpoint.  All three share the same guard pattern: acquire the trigger
lock, confirm the agent is idle, then fire.

The wakeword listens to the edge server's microphone stream between calls
(guava-audio captures it), so it needs no audio library of its own.
"""

from __future__ import annotations

import logging
import select
import sys
import time
from typing import TYPE_CHECKING, Callable

import httpx
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI
from websockets.sync.client import connect as ws_connect

from .utils import check_response

if TYPE_CHECKING:
    from .agent import Agent

logger = logging.getLogger("guava.edge_wake")

WAKEWORD_THRESHOLD = 0.9
WAKEWORD_PATIENCE = 3
WAKEWORD_COOLDOWN = 1.5

CALL_MATERIALIZE_TIMEOUT = 30


def _fire_trigger(
    agent: Agent,
    trigger_name: str,
    trigger_url: str,
) -> None:
    """Acquire the trigger lock, guard on idle, POST the trigger.

    Returns without firing if a call is already active.  After a
    successful POST, waits up to CALL_MATERIALIZE_TIMEOUT seconds for
    the call to connect and finish.  If the call never materialises
    (WebSocket failure, server crash, etc.) the idle flag is restored
    so trigger loops don't block forever.
    """
    with agent._edge_trigger_lock:
        if not agent._edge_idle.is_set():
            return
        agent._edge_trigger = trigger_name
        agent._edge_idle.clear()
        try:
            check_response(httpx.post(
                trigger_url,
                headers=agent._client._get_headers(),
            ))
            logger.debug("Starting call triggered by %s.", trigger_name)
        except Exception:
            logger.exception("Failed to trigger local call from %s", trigger_name)
            agent._edge_idle.set()
            return

    if agent._edge_idle.wait(timeout=CALL_MATERIALIZE_TIMEOUT):
        return

    with agent._edge_trigger_lock:
        # Only reset if _init_call never consumed the trigger.
        # If _edge_trigger is None, a call connected and is still running.
        if agent._edge_trigger is None:
            return
        logger.warning(
            "Call from %s trigger did not materialise within %ds, resetting.",
            trigger_name,
            CALL_MATERIALIZE_TIMEOUT,
        )
        agent._edge_trigger = None
        agent._edge_idle.set()


AUDIO_STALL_TIMEOUT = 10
# 80 ms of 16 kHz audio: what nanowakeword's own microphone loop feeds predict().
WAKEWORD_CHUNK_BYTES = 1280 * 2


def run_wakeword_loop(agent: Agent, trigger_url: str, wake_audio_url: str) -> None:
    """Listen for the wakeword between calls, on the edge server's microphone
    stream (16 kHz i16 PCM), and start a call when it's heard."""
    import numpy as np

    interp = agent._wakeword_interpreter

    while True:
        agent._edge_idle.wait()
        detected = False
        streak = 0
        last_detection = 0.0
        try:
            with ws_connect(
                wake_audio_url,
                additional_headers=agent._client._get_headers(),
                open_timeout=10,
                close_timeout=2,
            ) as ws:
                interp.reset()
                pending = bytearray()
                while not detected:
                    try:
                        message = ws.recv(timeout=AUDIO_STALL_TIMEOUT)
                    except TimeoutError:
                        # No audio flows during a call; otherwise reconnect.
                        if agent._edge_idle.is_set():
                            logger.warning("No audio for %ds, reconnecting the wakeword listener…", AUDIO_STALL_TIMEOUT)
                        break
                    if not agent._edge_idle.is_set():
                        break
                    if isinstance(message, bytes):
                        pending.extend(message)
                    while len(pending) >= WAKEWORD_CHUNK_BYTES and not detected:
                        chunk = np.frombuffer(bytes(pending[:WAKEWORD_CHUNK_BYTES]), dtype=np.int16)
                        del pending[:WAKEWORD_CHUNK_BYTES]
                        interp.predict(chunk)
                        verifier = interp.verifier_score
                        if verifier >= WAKEWORD_THRESHOLD:
                            streak += 1
                            now = time.monotonic()
                            if streak >= WAKEWORD_PATIENCE and (now - last_detection) > WAKEWORD_COOLDOWN:
                                logger.debug("Wakeword Score (score=%.3f, streak=%d)", verifier, streak)
                                logger.info("Wakeword detected")
                                last_detection = now
                                interp.reset()
                                detected = True
                        else:
                            streak = 0
        except InvalidStatus as e:
            # The server is up but refused the stream, so retrying won't help.
            logger.error(
                "The edge server refused the wakeword audio stream (HTTP %d). Wakeword detection stopped.",
                e.response.status_code,
            )
            return
        except (OSError, InvalidURI, InvalidHandshake, ConnectionClosed):
            # The edge server isn't up yet, or went away: try again shortly.
            # (TimeoutError, from a slow open, is an OSError.)
            logger.debug("Wakeword audio stream unavailable, retrying", exc_info=True)
            time.sleep(1)
            continue
        except Exception:
            # The wakeword model or onnxruntime failed: retrying won't fix it.
            logger.exception("Wakeword listener raised an exception. Wakeword detection stopped.")
            return

        if detected:
            _fire_trigger(agent, "wakeword", trigger_url)


def run_wake_loop(
    agent: Agent,
    trigger_url: str,
    wake_fn: Callable[[], None],
) -> None:
    while True:
        agent._edge_idle.wait()
        try:
            wake_fn()
        except Exception:
            logger.exception("Wake trigger function raised an exception")
            break

        _fire_trigger(agent, "wake", trigger_url)


def run_button_loop(
    agent: Agent,
    trigger_url: str,
    *,
    has_wakeword: bool,
) -> None:
    prompt = "Press Enter to start a call"
    if has_wakeword:
        prompt += " (or say the wakeword)"
    prompt += "...\n"
    sys.stdout.write(prompt)
    sys.stdout.flush()

    while True:
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 1.0)
        except (ValueError, OSError):
            logger.debug("stdin closed, stopping button-press trigger.")
            break
        if not ready:
            continue
        try:
            line = sys.stdin.readline()
        except EOFError:
            break
        if not line:
            break

        _fire_trigger(agent, "press_enter", trigger_url)
        agent._edge_idle.wait()

        sys.stdout.write(prompt)
        sys.stdout.flush()
