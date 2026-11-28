"""
audio_feedback.py - Efeitos Sonoros Sintetizados em Memória + Síntese de Voz Neural (Edge-TTS).

- Sem janelas visuais: toda sinalização para o usuário ocorre por efeitos sonoros (SFX)
  claros e distintos + avisos por voz neural em Português do Brasil.
- 100% instrumentado com Debug Logs.
"""

import asyncio
import io
import math
import os
import re
import struct
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from logger import dbg, log_execution_time

try:
    os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
    import pygame
    HAS_PYGAME = True
except ImportError:
    HAS_PYGAME = False

try:
    import winsound
    HAS_WINSOUND = True
except ImportError:
    HAS_WINSOUND = False

try:
    import edge_tts
    HAS_EDGE_TTS = True
except ImportError:
    HAS_EDGE_TTS = False


class SoundEffectsAndTTS:
    """Gerencia efeitos sonoros de indicação de estado e leitura em voz alta (TTS)."""

    DEFAULT_VOICE = "pt-BR-AntonioNeural"  # Alternativa: "pt-BR-FranciscaNeural"

    def __init__(self, voice: str = DEFAULT_VOICE, volume: float = 0.85) -> None:
        self.voice = voice
        self.volume = max(0.1, min(1.0, volume))
        self._mixer_initialized = False
        self._tts_lock = threading.RLock()
        self._stop_requested = threading.Event()
        self._is_speaking = threading.Event()
        self.last_stop_reason: str = ""
        self._sfx_cache: dict[str, bytes] = {}
        self._temp_dir = Path(tempfile.gettempdir()) / "agy_voice_tts"
        self._temp_dir.mkdir(parents=True, exist_ok=True)

        self._init_audio_backend()
        self._prebuild_all_sfx()

    @log_execution_time("SFX")
    def _init_audio_backend(self) -> None:
        if HAS_PYGAME:
            try:
                pygame.mixer.init(frequency=44100, size=-16, channels=1, buffer=1024)
                self._mixer_initialized = True
                dbg.info(
                    "SFX",
                    "Pygame mixer inicializado com sucesso",
                    freq=44100,
                    channels=1,
                    voice=self.voice,
                )
            except Exception as exc:
                dbg.warn("SFX", f"Falha ao iniciar pygame.mixer, usando winsound como fallback: {exc}")
                self._mixer_initialized = False
        else:
            dbg.warn("SFX", "Pygame não disponível; usando winsound para efeitos sonoros")

    def _synthesize_tone_sequence(
        self,
        notes: List[Tuple[float, float, float]],
        sample_rate: int = 44100,
    ) -> bytes:
        """
        Gera um arquivo WAV em memória a partir de uma lista de notas:
        [(freq_hz, duration_sec, volume_0_to_1), ...]
        Usa envelope suave de attack/release (fade-in/fade-out) para um som agradável e moderno.
        """
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)  # 16-bit PCM
            wav_file.setframerate(sample_rate)

            frames = bytearray()
            for freq, duration, amp in notes:
                num_samples = int(sample_rate * duration)
                attack_samples = min(int(sample_rate * 0.012), num_samples // 4)
                release_samples = min(int(sample_rate * 0.025), num_samples // 3)

                for i in range(num_samples):
                    if freq <= 0:
                        sample_val = 0.0
                    else:
                        t = i / sample_rate
                        # Harmônico fundamental + toque suave de 2º harmônico para timbre cristalino
                        wave_val = 0.85 * math.sin(2.0 * math.pi * freq * t) + 0.15 * math.sin(
                            4.0 * math.pi * freq * t
                        )
                        env = 1.0
                        if i < attack_samples and attack_samples > 0:
                            env = i / attack_samples
                        elif i > num_samples - release_samples and release_samples > 0:
                            env = (num_samples - i) / release_samples

                        sample_val = wave_val * env * amp * self.volume

                    pcm_int = max(-32767, min(32767, int(sample_val * 32767)))
                    frames.extend(struct.pack("<h", pcm_int))

            wav_file.writeframes(bytes(frames))

        return buf.getvalue()

    def _prebuild_all_sfx(self) -> None:
        """Pré-sintetiza todos os efeitos sonoros de indicação de estado na memória."""
        presets = {
            # Sistema iniciado e pronto
            "ready": [(523.25, 0.08, 0.45), (659.25, 0.08, 0.50), (1046.50, 0.14, 0.55)],
            # Começou a escutar você (após wake word, PTT, ou perguntando se deve ler)
            "listening_start": [(587.33, 0.07, 0.50), (880.00, 0.11, 0.60)],
            # Detectou que você terminou de falar e está processando o áudio (feedback instantâneo!)
            "speech_captured": [(783.99, 0.05, 0.40), (659.25, 0.06, 0.45)],
            # Comando capturado e sendo enviado ao chat da IDE
            "command_accepted": [(659.25, 0.06, 0.50), (783.99, 0.06, 0.55), (1174.66, 0.12, 0.60)],
            # Mensagem injetada com sucesso no DOM do chat
            "message_sent": [(987.77, 0.06, 0.45), (1318.51, 0.10, 0.50)],
            # Nova resposta do Agente chegou no chat!
            "new_message": [(783.99, 0.09, 0.55), (987.77, 0.09, 0.55), (1174.66, 0.16, 0.60)],
            # Usuário escolheu NÃO ler ou silêncio/cancelar
            "skip": [(440.00, 0.08, 0.45), (329.63, 0.12, 0.40)],
            # Desligamento limpo do programa AGY-Voice
            "shutdown": [(659.25, 0.09, 0.45), (523.25, 0.09, 0.42), (392.00, 0.16, 0.40)],
            # Erro ou aviso de falha
            "error": [(220.00, 0.12, 0.60), (0.0, 0.04, 0.0), (196.00, 0.18, 0.60)],
        }
        for name, notes in presets.items():
            self._sfx_cache[name] = self._synthesize_tone_sequence(notes)
        dbg.debug("SFX", "Efeitos sonoros pré-carregados em memória", presets=list(self._sfx_cache.keys()))

    def play_sfx(self, name: str, blocking: bool = True) -> None:
        """Toca um efeito sonoro de estado e registra nos logs de debug."""
        wav_bytes = self._sfx_cache.get(name)
        if not wav_bytes:
            dbg.warn("SFX", f"Efeito sonoro '{name}' não encontrado no cache")
            return

        t0 = time.perf_counter()
        dbg.info("SFX", f"Tocando efeito sonoro: [{name.upper()}]", blocking=blocking, bytes=len(wav_bytes))
        try:
            if self._mixer_initialized and HAS_PYGAME:
                sound = pygame.mixer.Sound(file=io.BytesIO(wav_bytes))
                channel = sound.play()
                if blocking and channel is not None:
                    while channel.get_busy():
                        time.sleep(0.01)
            elif HAS_WINSOUND:
                flags = winsound.SND_MEMORY | (0 if blocking else winsound.SND_ASYNC)
                winsound.PlaySound(wav_bytes, flags)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            dbg.debug("SFX", f"Efeito sonoro [{name.upper()}] concluído", duration_ms=round(dt_ms, 1))
        except Exception as exc:
            dbg.error("SFX", f"Erro ao reproduzir efeito sonoro '{name}': {exc}")

    @staticmethod
    def clean_markdown_for_speech(raw_text: str, max_chars: int = 2800) -> str:
        """
        Limpa sintaxe Markdown, blocos de código gigantes e links de arquivo para que
        a leitura em voz alta soe limpa e natural em Português.
        """
        if not raw_text:
            return ""

        text = raw_text.strip()

        # Substitui blocos de código extensos ```lang ... ``` por aviso falado curto
        def _replace_code_block(match: re.Match) -> str:
            lang = (match.group(1) or "").strip()
            code_lines = (match.group(2) or "").strip().splitlines()
            if len(code_lines) <= 2 and len(match.group(2)) < 90:
                return f" {match.group(2).strip()} "
            lang_label = f" em {lang}" if lang else ""
            return f" [Bloco de código{lang_label} com {len(code_lines)} linhas omitido na leitura.] "

        text = re.sub(r"```([a-zA-Z0-9_-]*)\n(.*?)```", _replace_code_block, text, flags=re.DOTALL)

        # Links markdown [texto](url) -> mantém apenas o texto
        text = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", text)

        # URLs soltas longas
        text = re.sub(r"https?://\S+", " link ", text)
        text = re.sub(r"file:///\S+", " arquivo ", text)

        # Remove marcadores de cabeçalho, negrito, crases e tabelas
        text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
        text = text.replace("**", "").replace("__", "").replace("`", "")
        text = re.sub(r"^\s*[-*>|]+\s*", "", text, flags=re.MULTILINE)
        text = re.sub(r"\n{2,}", ". ", text)
        text = re.sub(r"\s+", " ", text).strip()

        if len(text) > max_chars:
            text = text[:max_chars].rsplit(" ", 1)[0] + "... Resposta longa truncada na leitura de voz."

        return text

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking.is_set()

    def stop_speaking(self, reason: str = "manual") -> None:
        """Interrompe imediatamente qualquer fala em andamento."""
        if self._is_speaking.is_set():
            dbg.info("TTS", f"Solicitada interrupção imediata da fala TTS", reason=reason)
            self.last_stop_reason = reason
            self._stop_requested.set()
            if self._mixer_initialized and HAS_PYGAME:
                try:
                    pygame.mixer.music.stop()
                except Exception:
                    pass

    @log_execution_time("TTS")
    def speak(
        self,
        text: str,
        clean_markdown: bool = True,
        interrupt_check: Optional[Callable[[], bool]] = None,
        on_playback_start: Optional[Callable[[str], None]] = None,
        on_playback_end: Optional[Callable[[], None]] = None,
    ) -> bool:
        """
        Converte `text` em fala usando `edge-tts` e reproduz via `pygame.mixer.music`.
        Retorna True se falou até o fim, False se foi interrompido ou falhou.
        """
        with self._tts_lock:
            self._stop_requested.clear()
            self.last_stop_reason = ""
            spoken_text = self.clean_markdown_for_speech(text) if clean_markdown else text.strip()
            if not spoken_text:
                dbg.warn("TTS", "Texto vazio após limpeza de Markdown; nada para sintetizar")
                return False

            dbg.info(
                "TTS",
                "Iniciando síntese Edge-TTS",
                voice=self.voice,
                raw_len=len(text),
                clean_len=len(spoken_text),
                preview=spoken_text[:120],
            )

            mp3_path = self._temp_dir / f"tts_{int(time.time() * 1000)}_{threading.get_ident()}.mp3"
            playback_started = False
            try:
                t_synth = time.perf_counter()
                asyncio.run(self._generate_edge_tts_file(spoken_text, mp3_path))
                synth_ms = (time.perf_counter() - t_synth) * 1000.0
                file_size = mp3_path.stat().st_size if mp3_path.exists() else 0
                dbg.debug(
                    "TTS",
                    "Arquivo de áudio MP3 gerado pelo Edge-TTS",
                    synth_ms=round(synth_ms, 1),
                    bytes=file_size,
                    path=str(mp3_path),
                )

                if file_size == 0:
                    dbg.error("TTS", "Arquivo MP3 gerado está vazio!", exc_info=False)
                    return False

                if not (self._mixer_initialized and HAS_PYGAME):
                    dbg.warn("TTS", "Pygame mixer indisponível para reproduzir MP3")
                    return False

                self._is_speaking.set()
                pygame.mixer.music.load(str(mp3_path))
                pygame.mixer.music.set_volume(self.volume)
                pygame.mixer.music.play()
                playback_started = True

                if on_playback_start is not None:
                    try:
                        on_playback_start(spoken_text)
                    except Exception as cb_exc:
                        dbg.warn("TTS", f"Erro no callback on_playback_start: {cb_exc}")

                t_play = time.perf_counter()
                # O Edge-TTS adiciona ~1.3s de silêncio mudo no final de todo MP3.
                # Para perguntas curtas (ex: "Ler resposta?"), encerramos a espera antes da cauda muda para abrir o microfone na hora!
                max_short_wait = 1.45 if len(spoken_text) <= 18 else None
                while pygame.mixer.music.get_busy():
                    if max_short_wait is not None and (time.perf_counter() - t_play) >= max_short_wait:
                        pygame.mixer.music.stop()
                        break
                    if self._stop_requested.is_set():
                        pygame.mixer.music.stop()
                        dbg.info("TTS", "Reprodução TTS interrompida por stop_requested")
                        return False
                    if interrupt_check is not None and interrupt_check():
                        pygame.mixer.music.stop()
                        dbg.info("TTS", "Reprodução TTS interrompida por callback interrupt_check")
                        return False
                    time.sleep(0.02)

                play_ms = (time.perf_counter() - t_play) * 1000.0
                dbg.info("TTS", "Leitura em voz alta concluída com sucesso", play_ms=round(play_ms, 1))
                return True

            except Exception as exc:
                dbg.error("TTS", f"Erro durante síntese/reprodução TTS: {exc}")
                return False
            finally:
                if playback_started and on_playback_end is not None:
                    try:
                        on_playback_end()
                    except Exception as cb_end_exc:
                        dbg.warn("TTS", f"Erro no callback on_playback_end: {cb_end_exc}")
                self._is_speaking.clear()
                try:
                    if self._mixer_initialized and HAS_PYGAME:
                        pygame.mixer.music.unload()
                except Exception:
                    pass
                try:
                    if mp3_path.exists():
                        mp3_path.unlink()
                except Exception:
                    pass

    async def _generate_edge_tts_file(self, text: str, output_path: Path) -> None:
        communicate = edge_tts.Communicate(text=text, voice=self.voice, rate="+8%")
        await communicate.save(str(output_path))
