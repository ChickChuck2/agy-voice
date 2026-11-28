import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
SERVICE_DIR = ROOT_DIR / "service"
for p in (str(ROOT_DIR), str(SERVICE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from service.cdp_bridge import AntigravityCDPBridge
from service.groq_intent import GroqVoiceIntentClassifier
from service.main import AntigravityVoiceOrchestrator
from service.voice_listener import VoiceCommandListener


class FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestGroqIntentClassifier(unittest.TestCase):
    def test_valid_classification_and_thresholds(self) -> None:
        clf = GroqVoiceIntentClassifier(api_key="gsk_fake_test_key_000")
        mock_payload = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "intent": "stop",
                            "confidence": 0.94,
                            "reason": "pedido claro para parar",
                        })
                    }
                }
            ]
        }
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(mock_payload)):
            res = clf.classify(["chega disso aí"], context="barge_in", currently_speaking="bla bla")
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "stop")
        self.assertGreaterEqual(res[1], 0.9)

    def test_low_confidence_shutdown_rejected(self) -> None:
        clf = GroqVoiceIntentClassifier(api_key="gsk_fake_test_key_000")
        mock_payload = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "intent": "shutdown",
                            "confidence": 0.65,
                            "reason": "incerto",
                        })
                    }
                }
            ]
        }
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(mock_payload)):
            res = clf.classify(["talvez fechar"], context="command")
        self.assertEqual(res[0], "none")

    def test_network_error_returns_none_for_fallback(self) -> None:
        clf = GroqVoiceIntentClassifier(api_key="gsk_fake_test_key_000")
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timeout")):
            res = clf.classify(["cala a boca"], context="barge_in")
        self.assertIsNone(res)


class TestVoiceCommandListenerIntents(unittest.TestCase):
    def setUp(self) -> None:
        self.listener = VoiceCommandListener.__new__(VoiceCommandListener)
        self.listener.mic_index = None
        self.listener.language = "pt-BR"
        self.listener.base_calibrated_threshold = 390.0
        self.listener.intent_classifier = GroqVoiceIntentClassifier(api_key="")

    def test_fast_path_barge_in_stop(self) -> None:
        res = self.listener.detect_barge_in_command(["cala a boca"], spoken_text="Aqui está a explicação.")
        self.assertEqual(res, ("stop", "cala a boca"))

        res2 = self.listener.detect_barge_in_command(["silêncio por favor"], spoken_text="Qualquer texto")
        self.assertEqual(res2[0], "stop")

    def test_anti_echo_blocks_soft_words_inside_spoken_text(self) -> None:
        spoken = "Você pode usar esse comando para parar o servidor ou repetir o ciclo."
        # "para" e "repetir" aparecem no texto que o TTS está lendo -> eco ignorado no fallback
        self.assertIsNone(self.listener.parse_barge_in_command_regex(["para"], spoken_text=spoken))
        self.assertIsNone(self.listener.parse_barge_in_command_regex(["repetir"], spoken_text=spoken))
        # Mas "cala a boca" não é palavra genérica -> sempre interrompe!
        res = self.listener.detect_barge_in_command(["cala a boca"], spoken_text=spoken)
        self.assertEqual(res[0], "stop")

    def test_barge_in_repeat_and_shutdown_fallback(self) -> None:
        rep = self.listener.detect_barge_in_command(["fala de novo"], spoken_text="O servidor respondeu 200 ok.")
        self.assertEqual(rep[0], "repeat")

        shut = self.listener.detect_barge_in_command(["fecha o programa"], spoken_text="O servidor respondeu 200 ok.")
        self.assertEqual(shut[0], "shutdown")

    def test_anchored_local_commands_vs_programming_prompts(self) -> None:
        # Comandos locais válidos após wake-word
        self.assertEqual(self.listener.detect_local_control_command("repete por favor"), "repeat")
        self.assertEqual(self.listener.detect_local_control_command("lê de novo"), "repeat")
        self.assertEqual(self.listener.detect_local_control_command("cala a boca"), "stop")
        self.assertEqual(self.listener.detect_local_control_command("fecha o programa agora"), "shutdown")
        self.assertEqual(self.listener.detect_local_control_command("se desliga"), "shutdown")

        # Prompts de programação NÃO podem ser interceptados
        self.assertIsNone(
            self.listener.detect_local_control_command("cria uma função para fechar o programa")
        )
        self.assertIsNone(
            self.listener.detect_local_control_command("como desligar o servidor em python")
        )
        self.assertIsNone(
            self.listener.detect_local_control_command("faz um loop para repetir esse teste 5 vezes")
        )

    def test_post_tts_repeat_window(self) -> None:
        self.assertTrue(self.listener.detect_post_tts_repeat(["não entendi, pode repetir"]))
        self.assertFalse(self.listener.detect_post_tts_repeat(["beleza obrigado pode continuar o trabalho"]))


class TestDynamicModelQuotasGrouping(unittest.TestCase):
    def test_dynamic_grouping_and_updates(self) -> None:
        raw = [
            {"label": "Gemini 4 Neon (High)", "remaining_pct": 12.4, "reset_ts": "1796314090", "tag": "New", "disabled": False},
            {"label": "Gemini 4 Neon (Low)", "remaining_pct": 12.4, "reset_ts": "1796314090", "tag": "New", "disabled": False},
            {"label": "Orchestrator (Neon)", "remaining_pct": 12.4, "reset_ts": "1796314090", "tag": "New", "disabled": False},
            {"label": "Claude Opus 5.5 (Medium)", "remaining_pct": 100.0, "reset_ts": "1795859110", "tag": "New", "disabled": False},
            {"label": "Claude Opus 5.5 (High)", "remaining_pct": 85.0, "reset_ts": "1795859110", "tag": "New", "disabled": False},
            {"label": "Novo Modelo X (Max)", "remaining_pct": 64.5, "reset_ts": None, "tag": "", "disabled": False},
        ]
        grouped = AntigravityCDPBridge.group_model_quotas(raw, selected_label="Orchestrator (Neon)")
        names = [g["name"] for g in grouped]

        # Gemini 4 Neon agrupa Low/High porque compartilham 12.4%; Opus 5.5 separa porque Medium=100% e High=85%
        self.assertIn("Gemini 4 Neon", names)
        self.assertIn("Orchestrator (Neon)", names)
        self.assertIn("Claude Opus 5.5 (Medium)", names)
        self.assertIn("Claude Opus 5.5 (High)", names)
        self.assertIn("Novo Modelo X", names)

        orch = next(g for g in grouped if g["name"] == "Orchestrator (Neon)")
        self.assertTrue(orch["is_selected"])
        self.assertEqual(orch["remaining_pct"], 12.4)


class TestOrchestratorVoiceFlows(unittest.TestCase):
    def _make_orchestrator(self) -> AntigravityVoiceOrchestrator:
        orch = AntigravityVoiceOrchestrator.__new__(AntigravityVoiceOrchestrator)
        orch.state = "IDLE_LISTENING"
        orch.mic_muted = False
        orch.auto_read_pc = False
        orch._running = __import__("threading").Event()
        orch._running.set()
        orch._shutdown_requested = __import__("threading").Event()
        orch._remote_read_latest_requested = __import__("threading").Event()
        orch._last_spoken_text = ""
        orch._last_spoken_clean_markdown = True
        orch._last_tts_finished_at = 0.0
        orch.audio = MagicMock()
        orch.cdp = MagicMock()
        orch.watcher = MagicMock()
        orch.remote_sync = MagicMock()
        orch.listener = MagicMock()
        orch.listener.intent_classifier = MagicMock()
        orch.listener.intent_classifier.enabled = False
        return orch

    def test_repeat_flow_during_barge_in(self) -> None:
        orch = self._make_orchestrator()
        call_count = {"n": 0}

        def fake_speak(text, clean_markdown=True, on_playback_start=None, on_playback_end=None):
            call_count["n"] += 1
            if call_count["n"] == 1 and on_playback_start is not None:
                # Simula usuário dizendo "repete" durante a 1ª leitura
                def trigger_repeat(stop_ev, spoken, on_act):
                    on_act("repeat", "repete")
                orch.listener.run_barge_in_monitor.side_effect = trigger_repeat
                on_playback_start(text)
                import time
                time.sleep(0.05)
                if on_playback_end:
                    on_playback_end()
                return False
            # 2ª leitura completa sem interrupção
            orch.listener.run_barge_in_monitor.side_effect = lambda *a, **k: None
            if on_playback_start:
                on_playback_start(text)
            if on_playback_end:
                on_playback_end()
            return True

        orch.audio.speak.side_effect = fake_speak
        outcome = orch._speak_with_barge_in("Esta é uma resposta suficientemente longa para testar barge-in.")
        self.assertEqual(outcome, "completed")
        self.assertEqual(call_count["n"], 2)
        self.assertEqual(orch._last_spoken_text, "Esta é uma resposta suficientemente longa para testar barge-in.")

    def test_shutdown_flow(self) -> None:
        orch = self._make_orchestrator()
        orch._initiate_shutdown(reason="test_voice")
        self.assertTrue(orch._shutdown_requested.is_set())
        self.assertFalse(orch._running.is_set())
        orch.audio.stop_speaking.assert_called_once()
        orch.audio.play_sfx.assert_called_with("shutdown", blocking=True)


if __name__ == "__main__":
    unittest.main()
