"""
voice_listener.py - Captura Contínua de Microfone (Stream Persistente sem gaps!),
Reconhecimento Google STT Multi-Alternativas (`show_all=True`) e Detecção Fonética Inteligente.

Por que esta versão resolve 100% das falhas de chamada:
1. Mantém o stream do microfone aberto continuamente (sem fechar e reabrir a cada 2.5s,
   o que antes cortava o "Anti-" no início da fala!).
2. Usa `recognize_google(..., show_all=True)` para inspecionar TODAS as 5 hipóteses de transcrição
   retornadas pelo Google STT — se qualquer hipótese contiver "Antigravity" (ou variação fonética como
   "Craft", "Gravity", "Instagram", "Antiga"), o comando é aceito na hora!
3. Se você falar uma frase direcionada ao microfone e nenhuma hipótese tiver a wake-word, emite
   um som suave e mostra nos logs todas as hipóteses que o Google ouviu.
"""

import re
import threading
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Tuple

import speech_recognition as sr

try:
    from service.groq_intent import GroqVoiceIntentClassifier
    from service.logger import dbg, log_execution_time
except ImportError:
    from groq_intent import GroqVoiceIntentClassifier
    from logger import dbg, log_execution_time

# Variações fonéticas que o Google STT (pt-BR) produz quando o usuário diz "Antigravity"
# Também inclui comandos diretos como "ler resposta" / "leia a mensagem"
WAKE_WORD_PATTERNS = [
    r"\b(?:antig[ao]s?\s+|anti\s*[-_]*\s*|ante\s*[-_]*\s*|onde\s+|auntie\s+|and\s+)?gravit(?:y|e|i|idade|o|a)?\b",
    r"\banti\s*[-_]*\s*gra(?:vit\w*|v\w*|f\w*)?\b",
    r"\bantigra\w*\b",
    r"\bantigravity\b",
    r"\bantigravidade\b",
    r"\bantigo\b",
    r"\bantiga\b",
    r"\binstagra\w*\b",
    r"\b(?:anti\s+|ante\s+|a\s+|o\s+)?(?:craft|kraft|grafite|gr[aá]ficos?|grav[ei]\w*)\b",
    r"\bassistente\b",
    r"\bagente\b",
]

COMBINED_WAKE_REGEX = re.compile(
    r"^(?:ei\s+|oi\s+|ol[aá]\s+|ok\s+|hey\s+|ô\s+|e\s+|a\s+|o\s+)*(" + "|".join(WAKE_WORD_PATTERNS) + r")[\s,.:;!-]*(.*)$",
    re.IGNORECASE,
)

# Palavras para confirmar leitura em voz alta ("Ler ou não?")
AFFIRMATIVE_PATTERNS = re.compile(
    r"\b(sim|si|se|sin|cin|assim|ler|l[eê]|leia|pode\s+ler|pode|claro|com\s+certeza|por\s+favor|ok|beleza|manda|fala|ouvir|escutar|vai|isso|positivo|uhum)\b",
    re.IGNORECASE,
)

NEGATIVE_PATTERNS = re.compile(
    r"\b(n[aã]o|nao|ignorar|ignore|pular|pule|deixa|cancelar|cancela|sil[eê]ncio|cala|agora\s+n[aã]o)\b",
    re.IGNORECASE,
)

STOP_SPEAKING_PATTERNS = re.compile(
    r"\b(parar|pare|stop|cala\s+a\s+boca|sil[eê]ncio|cancelar\s+leitura|chega)\b",
    re.IGNORECASE,
)

# ==========================================================================
# Fallback Regex para Comandos Locais & Barge-In (sem acentos, lowercase)
# ==========================================================================

# Frases fortes: interrompem TTS em 0ms (fast-path) sem precisar esperar rede
BARGE_IN_STOP_STRONG = re.compile(
    r"\b("
    r"cal[ae]\s*(?:a\s+)?boca|"
    r"calado|"
    r"fi(?:ca|que)\s+quiet[oa]|"
    r"silencio|"
    r"shiu|xiu|"
    r"par[ae]\s+de\s+(?:falar|ler)|"
    r"pode\s+parar(?:\s+de\s+falar)?|"
    r"para\s+ai|"
    r"cancel[ae]r?\s+(?:a\s+)?leitura|"
    r"parar\s+(?:a\s+)?leitura|"
    r"para\s+tudo|"
    r"ja\s+deu|"
    r"stop"
    r")\b",
    re.IGNORECASE,
)

# Frases suaves: usadas no fallback com filtro anti-eco contra o texto sendo falado
BARGE_IN_STOP_SOFT = re.compile(
    r"\b(par[ae]|chega|cancel[ae]r?|ta\s+bom|chega\s+de\s+falar)\b",
    re.IGNORECASE,
)

BARGE_IN_REPEAT = re.compile(
    r"\b("
    r"repet[ae]|repetir|"
    r"(?:fal[ae]|l[eê]|leia|ler|diz|diga)\s+(?:de\s+novo|novamente|outra\s+vez)|"
    r"pode\s+repetir|"
    r"volta\s+(?:do\s+comeco|ao\s+inicio)|"
    r"comec[ae]\s+de\s+novo|"
    r"nao\s+(?:entendi|ouvi|escutei)"
    r")\b",
    re.IGNORECASE,
)

BARGE_IN_SHUTDOWN = re.compile(
    r"\b("
    r"fech[ae]r?\s+(?:o\s+)?(?:programa|app|aplicativo|servico|agy\s*voice|antigravity\s*voice)|"
    r"encerr[ae]r?\s+(?:o\s+)?(?:programa|app|aplicativo|servico|agy\s*voice)|"
    r"(?:se\s+)?deslig[ae]r?\s+(?:o\s+)?(?:programa|app|servico|sistema|tudo|agy\s*voice|antigravity\s*voice)|"
    r"se\s+deslig[ae]"
    r")\b",
    re.IGNORECASE,
)

SHORT_SHUTDOWN_SINGLE = re.compile(r"^(?:se\s+)?deslig[ae]r?$", re.IGNORECASE)

# Padrões ANCORADOS (^...$) após wake-word ("Antigravity, <cmd>") para evitar falsos positivos em prompts de código
LOCAL_CONTROL_STOP = re.compile(
    r"^(?:"
    r"cal[ae]\s*(?:a\s+)?boca|"
    r"calado|"
    r"fi(?:ca|que)\s+quiet[oa]|"
    r"silencio|"
    r"shiu|xiu|"
    r"par[ae]|"
    r"par[ae]\s+de\s+(?:falar|ler)|"
    r"pode\s+parar(?:\s+de\s+falar)?|"
    r"para\s+tudo|"
    r"cancel[ae]r?\s+(?:a\s+)?leitura|"
    r"parar\s+(?:a\s+)?leitura|"
    r"chega(?:\s+de\s+falar)?|"
    r"ta\s+bom|"
    r"stop"
    r")$",
    re.IGNORECASE,
)

LOCAL_CONTROL_REPEAT = re.compile(
    r"^(?:nao\s+(?:entendi|ouvi|escutei)\s+)?(?:"
    r"repet[ae]|repetir|"
    r"pode\s+repetir|"
    r"repet[ae]\s+(?:isso|a\s+mensagem|a\s+resposta|a\s+ultima(?:\s+(?:mensagem|resposta))?)|"
    r"(?:fal[ae]|l[eê]|leia|ler|diz|diga)\s+(?:de\s+novo|novamente|outra\s+vez)|"
    r"(?:l[eê]|leia|ler)\s+(?:a\s+)?(?:ultima\s+)?(?:mensagem|resposta)(?:\s+(?:de\s+novo|novamente))?|"
    r"volta\s+(?:do\s+comeco|ao\s+inicio)|"
    r"comec[ae]\s+de\s+novo|"
    r"nao\s+(?:entendi|ouvi|escutei)"
    r")$",
    re.IGNORECASE,
)

LOCAL_CONTROL_SHUTDOWN = re.compile(
    r"^(?:"
    r"(?:se\s+)?deslig[ae]r?(?:\s+(?:o\s+)?(?:programa|app|aplicativo|servico|sistema|tudo|agy\s*voice|antigravity\s*voice))?|"
    r"pode\s+(?:se\s+)?desligar|"
    r"fech[ae]r?\s+(?:o\s+)?(?:programa|app|aplicativo|servico|agy\s*voice|antigravity\s*voice)|"
    r"pode\s+fechar(?:\s+(?:o\s+)?programa)?|"
    r"encerr[ae]r?(?:\s+(?:o\s+)?(?:programa|app|servico|agy\s*voice))?|"
    r"sair(?:\s+do\s+programa)?"
    r")$",
    re.IGNORECASE,
)

FILLER_WORDS_RE = re.compile(
    r"\b(?:por\s+favor|por\s+gentileza|por\s+obsequio|agora|ja|ai|aqui|pra\s+mim|para\s+mim|pode|consegue)\b",
    re.IGNORECASE,
)


def strip_accents(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"
    )


def normalize_intent_text(text: str) -> str:
    """Remove acentos, pontuação e espaços extras para comparação segura de comandos PT-BR."""
    no_acc = strip_accents((text or "").lower())
    cleaned = re.sub(r"[^a-z0-9\s]", " ", no_acc)
    return re.sub(r"\s+", " ", cleaned).strip()


def _strip_polite_fillers(norm_text: str) -> str:
    stripped = FILLER_WORDS_RE.sub(" ", norm_text)
    return re.sub(r"\s+", " ", stripped).strip()


class VoiceCommandListener:
    """Gerencia o microfone com stream persistente e transcrição Google STT multi-hipóteses em PT-BR."""

    def __init__(
        self,
        mic_index: Optional[int] = None,
        language: str = "pt-BR",
        energy_threshold: int = 390,
        dynamic_energy: bool = False,
        on_speech_captured_sfx: Optional[Callable[[], None]] = None,
    ) -> None:
        self.mic_index = mic_index
        self.language = language
        self.on_speech_captured_sfx = on_speech_captured_sfx
        self.recognizer = sr.Recognizer()
        # Limiar FIXO (dynamic_energy=False): impede que o SpeechRecognition desça para 78 RMS (gravando ruído por 30s)
        # ou suba para 570 RMS (ficando surdo)!
        self.recognizer.energy_threshold = energy_threshold
        self.recognizer.dynamic_energy_threshold = False
        self.recognizer.pause_threshold = 1.15
        self.recognizer.non_speaking_duration = 0.40
        self.base_calibrated_threshold = float(energy_threshold)
        self.intent_classifier = GroqVoiceIntentClassifier()

    @staticmethod
    def list_microphones() -> List[Tuple[int, str]]:
        mics = []
        try:
            names = sr.Microphone.list_microphone_names()
            for idx, name in enumerate(names):
                mics.append((idx, name))
            dbg.info("MIC", f"{len(mics)} dispositivos de áudio detectados", devices=mics[:8])
        except Exception as exc:
            dbg.error("MIC", f"Falha ao listar microfones: {exc}")
        return mics

    @log_execution_time("MIC")
    def calibrate_ambient_noise(self, duration: float = 1.0) -> None:
        try:
            with sr.Microphone(device_index=self.mic_index) as source:
                dbg.info(
                    "MIC",
                    f"Calibrando ruído ambiente por {duration:.1f}s...",
                    mic_index=self.mic_index,
                    initial_threshold=round(self.recognizer.energy_threshold, 1),
                )
                self.recognizer.adjust_for_ambient_noise(source, duration=duration)
                # Garante que o limiar fique sempre na faixa saudável (370 a 430 RMS) acima do ruído do PC (que é ~300 RMS)
                calibrated = max(375.0, min(430.0, self.recognizer.energy_threshold * 1.15))
                self.recognizer.energy_threshold = calibrated
                self.recognizer.dynamic_energy_threshold = False
                self.base_calibrated_threshold = calibrated
                dbg.info(
                    "MIC",
                    "Calibração concluída",
                    calibrated_threshold=round(self.recognizer.energy_threshold, 1),
                )
        except Exception as exc:
            dbg.error("MIC", f"Erro ao calibrar microfone: {exc}")

    def transcribe_audio_with_alternatives(
        self,
        audio_data: sr.AudioData,
        context_tag: str = "IDLE",
    ) -> List[str]:
        """
        Envia `audio_data` ao Google STT com `show_all=True` para obter TODAS as hipóteses de transcrição!
        Retorna a lista de strings candidatas ordenadas por confiança.
        """
        t_stt = time.perf_counter()
        try:
            raw_resp = self.recognizer.recognize_google(
                audio_data,
                language=self.language,
                show_all=True,
            )
            stt_ms = (time.perf_counter() - t_stt) * 1000.0

            if not raw_resp or not isinstance(raw_resp, dict) or "alternative" not in raw_resp:
                dbg.debug(
                    "STT",
                    f"[{context_tag}] Áudio capturado sem fala reconhecida pelo Google STT",
                    stt_ms=round(stt_ms, 1),
                )
                return []

            alternatives: List[str] = []
            for alt in raw_resp.get("alternative", []):
                if isinstance(alt, dict) and alt.get("transcript"):
                    t_str = str(alt["transcript"]).strip()
                    if t_str and t_str not in alternatives:
                        alternatives.append(t_str)

            if alternatives:
                dbg.info(
                    "STT",
                    f"[{context_tag}] Transcrições recebidas: {alternatives}",
                    stt_ms=round(stt_ms, 1),
                    top=alternatives[0],
                    alt_count=len(alternatives),
                )
            return alternatives

        except sr.UnknownValueError:
            stt_ms = (time.perf_counter() - t_stt) * 1000.0
            dbg.debug("STT", f"[{context_tag}] Fala incompreensível (UnknownValueError)", stt_ms=round(stt_ms, 1))
            return []
        except sr.RequestError as req_exc:
            dbg.error("STT", f"[{context_tag}] Erro de rede na API Google STT: {req_exc}")
            return []
        except Exception as exc:
            dbg.error("STT", f"[{context_tag}] Exceção inesperada no STT: {exc}")
            return []

    def record_fixed_window_and_transcribe(
        self,
        source: sr.Microphone,
        duration: float = 3.2,
        context_tag: str = "READ_CHOICE",
    ) -> List[str]:
        """
        Grava INCONDICIONALMENTE por `duration` segundos (sem depender de energy_threshold!).
        Isso garante que palavras curtas ou suaves como "Sim", "Ler" ou "Não" NUNCA sejam
        ignoradas pelo detector de energia do PyAudio!
        """
        try:
            dbg.info(
                "MIC",
                f"[{context_tag}] Gravando janela fixa de {duration:.1f}s (captura 100% garantida sem filtro de volume)...",
            )
            t0 = time.perf_counter()
            audio_data = self.recognizer.record(source, duration=duration)
            rec_ms = (time.perf_counter() - t0) * 1000.0
            dbg.info(
                "MIC",
                f"[{context_tag}] Janela de {rec_ms:.0f}ms gravada ({len(audio_data.frame_data)} bytes)! Enviando ao STT...",
            )
            if self.on_speech_captured_sfx is not None:
                try:
                    self.on_speech_captured_sfx()
                except Exception:
                    pass
            return self.transcribe_audio_with_alternatives(audio_data, context_tag=context_tag)
        except Exception as exc:
            dbg.error("MIC", f"[{context_tag}] Erro ao gravar janela fixa: {exc}")
            return []

    def listen_from_open_source(
        self,
        source: sr.Microphone,
        timeout: float = 1.5,
        phrase_time_limit: float = 10.0,
        context_tag: str = "IDLE",
    ) -> List[str]:
        """
        Escuta a partir de um `source` JÁ ABERTO (zero perda de sílabas iniciais por reabertura de stream!).
        """
        try:
            t_listen = time.perf_counter()
            try:
                audio_data = self.recognizer.listen(
                    source,
                    timeout=timeout,
                    phrase_time_limit=phrase_time_limit,
                )
            except sr.WaitTimeoutError:
                return []

            listen_ms = (time.perf_counter() - t_listen) * 1000.0
            raw_bytes = len(audio_data.frame_data)
            dbg.info(
                "MIC",
                f"[{context_tag}] Fim de fala detectado em {listen_ms:.0f}ms! Enviando para STT...",
                capture_ms=round(listen_ms, 1),
                pcm_bytes=raw_bytes,
                energy_threshold=round(self.recognizer.energy_threshold, 1),
            )
            if self.on_speech_captured_sfx is not None:
                try:
                    self.on_speech_captured_sfx()
                except Exception:
                    pass

            return self.transcribe_audio_with_alternatives(audio_data, context_tag=context_tag)
        except Exception as exc:
            dbg.error("MIC", f"[{context_tag}] Erro ao escutar stream aberto: {exc}")
            return []

    def listen_and_transcribe_once(
        self,
        timeout: float = 4.0,
        phrase_time_limit: float = 9.0,
        context_tag: str = "IDLE",
        short_answer_mode: bool = False,
    ) -> Optional[str]:
        """Método avulso para quando precisamos abrir o microfone pontualmente (ex: confirmação Sim/Não)."""
        saved_energy = self.recognizer.energy_threshold
        saved_dynamic = self.recognizer.dynamic_energy_threshold
        saved_pause = self.recognizer.pause_threshold
        saved_non_speaking = self.recognizer.non_speaking_duration

        if short_answer_mode:
            self.recognizer.dynamic_energy_threshold = False
            # Limiar sensível (~155 RMS) para pegar "Sim" / "Ler" em voz normal sem falhar!
            self.recognizer.energy_threshold = min(175.0, max(135.0, self.base_calibrated_threshold * 0.90))
            self.recognizer.pause_threshold = 0.65
            self.recognizer.non_speaking_duration = 0.35

        try:
            with sr.Microphone(device_index=self.mic_index) as source:
                # Toca o bip DEPOIS que o microfone já abriu no Windows para zero perda do "Sim" imediato!
                alts = self.listen_from_open_source(
                    source,
                    timeout=timeout,
                    phrase_time_limit=phrase_time_limit,
                    context_tag=context_tag,
                )
                return alts[0] if alts else None
        except Exception as exc:
            dbg.error("MIC", f"[{context_tag}] Exceção na captura de microfone: {exc}")
            return None
        finally:
            if short_answer_mode:
                self.recognizer.energy_threshold = min(240.0, saved_energy)
                self.recognizer.dynamic_energy_threshold = saved_dynamic
                self.recognizer.pause_threshold = saved_pause
                self.recognizer.non_speaking_duration = saved_non_speaking

    @classmethod
    def match_wake_word_across_alternatives(cls, alternatives: List[str]) -> Tuple[bool, str, str]:
        """
        Testa todas as alternativas retornadas pelo Google STT.
        Retorna `(matched_wake_word, extracted_command, matched_transcript)`.
        """
        for alt in alternatives:
            is_wake, cmd = cls.parse_wake_word_command(alt, log_miss=False)
            if is_wake:
                return True, cmd, alt

        if alternatives:
            dbg.info(
                "STT",
                f"Fala ignorada (nenhuma alternativa continha Wake-Word 'Antigravity')",
                alternatives=alternatives,
            )
        return False, "", (alternatives[0] if alternatives else "")

    @staticmethod
    def parse_wake_word_command(transcript: str, log_miss: bool = True) -> Tuple[bool, str]:
        if not transcript:
            return False, ""

        clean = transcript.strip()
        m = COMBINED_WAKE_REGEX.match(clean)
        if m:
            wake_matched = m.group(1)
            remainder = (m.group(2) or "").strip(" ,.:;!?-")
            dbg.info(
                "STT",
                f"Wake-Word detectada! ('{wake_matched}')",
                raw_transcript=clean,
                extracted_command=remainder,
            )
            return True, remainder

        for pat in WAKE_WORD_PATTERNS:
            m_any = re.search(pat, clean, flags=re.IGNORECASE)
            if m_any:
                remainder = clean[m_any.end() :].strip(" ,.:;!?-")
                dbg.info(
                    "STT",
                    f"Wake-Word detectada na frase! ('{m_any.group(0)}')",
                    raw_transcript=clean,
                    extracted_command=remainder,
                )
                return True, remainder

        if log_miss:
            dbg.debug("STT", "Fala ignorada (sem Wake-Word 'Antigravity')", raw_transcript=clean)
        return False, ""

    @staticmethod
    def parse_yes_no_read_choice(transcript: Optional[str]) -> Optional[bool]:
        if not transcript:
            return None

        t = transcript.strip().lower()
        if NEGATIVE_PATTERNS.search(t):
            dbg.info("STT", f"Decisão de leitura interpretada como: NÃO LER ('{transcript}')")
            return False
        if AFFIRMATIVE_PATTERNS.search(t):
            dbg.info("STT", f"Decisão de leitura interpretada como: LER EM VOZ ALTA ('{transcript}')")
            return True

        dbg.warn("STT", f"Resposta ambígua para decisão de leitura: '{transcript}'")
        return None

    # ==========================================================================
    # Detecção Inteligente de Comandos Locais (Groq AI + Fast-Path + Fallback Regex)
    # ==========================================================================

    @classmethod
    def parse_barge_in_command_regex(
        cls,
        alternatives: List[str],
        spoken_text: str = "",
    ) -> Optional[Tuple[str, str]]:
        """Fallback determinístico por regex + proteção anti-eco durante TTS."""
        norm_spoken = normalize_intent_text(spoken_text)

        for alt in alternatives:
            norm = normalize_intent_text(alt)
            if not norm:
                continue
            words = norm.split()

            if BARGE_IN_STOP_STRONG.search(norm):
                return ("stop", alt)

            if BARGE_IN_SHUTDOWN.search(norm) or (len(words) <= 3 and SHORT_SHUTDOWN_SINGLE.match(_strip_polite_fillers(norm))):
                if not norm_spoken or ("deslig" not in norm_spoken and "fechar o programa" not in norm_spoken):
                    return ("shutdown", alt)

            if BARGE_IN_REPEAT.search(norm):
                if len(words) <= 6 and (not norm_spoken or norm not in norm_spoken):
                    return ("repeat", alt)

            m_soft = BARGE_IN_STOP_SOFT.search(norm)
            if m_soft and len(words) <= 4:
                token = m_soft.group(1)
                if not norm_spoken or token not in norm_spoken.split():
                    return ("stop", alt)

        return None

    @classmethod
    def parse_local_control_command_regex(cls, command_text: str) -> Optional[str]:
        """
        Fallback ancorado (^...$) para comandos ditos após a wake-word ("Antigravity, ...").
        Exige frase curta (<= 7 palavras) para nunca interceptar prompts de programação.
        """
        norm = normalize_intent_text(command_text)
        if not norm:
            return None
        words = norm.split()
        if len(words) > 7:
            return None

        candidates = [norm]
        no_fillers = _strip_polite_fillers(norm)
        if no_fillers and no_fillers != norm:
            candidates.append(no_fillers)

        for cand in candidates:
            if LOCAL_CONTROL_SHUTDOWN.match(cand):
                return "shutdown"
            if LOCAL_CONTROL_STOP.match(cand):
                return "stop"
            if LOCAL_CONTROL_REPEAT.match(cand):
                return "repeat"

        return None

    def detect_barge_in_command(
        self,
        alternatives: List[str],
        spoken_text: str = "",
    ) -> Optional[Tuple[str, str]]:
        """
        Detecta comandos durante a reprodução do TTS (Barge-In):
        1. Fast-path 0ms para comandos inequívocos ('cala a boca', 'silêncio', 'para de falar').
        2. Classificação semântica via Groq AI (com texto sendo falado para proteção anti-eco).
        3. Fallback regex se Groq estiver indisponível ou falhar.
        """
        if not alternatives:
            return None

        # 1. Fast-path 0ms (sem esperar chamada HTTP quando o usuário é direto)
        for alt in alternatives:
            norm = normalize_intent_text(alt)
            if norm and BARGE_IN_STOP_STRONG.search(norm):
                dbg.info("STT", f"[BARGE_IN] Fast-path STOP acionado ('{alt}')")
                return ("stop", alt)

        # 2. Classificação semântica via Groq AI
        if self.intent_classifier.enabled:
            groq_res = self.intent_classifier.classify(
                alternatives,
                context="barge_in",
                currently_speaking=spoken_text,
            )
            if groq_res is not None:
                intent, _, _ = groq_res
                if intent in ("stop", "repeat", "shutdown"):
                    return (intent, alternatives[0])
                return None

        # 3. Fallback regex
        return self.parse_barge_in_command_regex(alternatives, spoken_text=spoken_text)

    def detect_local_control_command(self, command_text: str) -> Optional[str]:
        """
        Classifica um comando dito após a wake-word ('Antigravity, <cmd>') em:
        'stop', 'repeat', 'shutdown' ou None (prompt normal para a IDE).
        """
        if not command_text or not command_text.strip():
            return None

        if self.intent_classifier.enabled:
            groq_res = self.intent_classifier.classify([command_text], context="command")
            if groq_res is not None:
                intent, _, _ = groq_res
                if intent in ("stop", "repeat", "shutdown"):
                    return intent
                return None

        return self.parse_local_control_command_regex(command_text)

    def detect_post_tts_repeat(self, alternatives: List[str]) -> bool:
        """
        Verifica se o usuário pediu para repetir logo após o fim de uma leitura (sem wake-word).
        """
        if not alternatives:
            return False

        # Ignora frases longas que claramente são conversas paralelas
        short_alts = [a for a in alternatives if len(normalize_intent_text(a).split()) <= 8]
        if not short_alts:
            return False

        if self.intent_classifier.enabled:
            groq_res = self.intent_classifier.classify(short_alts, context="post_tts_idle")
            if groq_res is not None:
                return groq_res[0] == "repeat"

        for alt in short_alts:
            if self.parse_local_control_command_regex(alt) == "repeat":
                return True
        return False

    def run_barge_in_monitor(
        self,
        stop_event: threading.Event,
        spoken_text: str,
        on_action: Callable[[str, str], None],
    ) -> None:
        """
        Thread paralela de escuta ativa APENAS enquanto o TTS reproduz áudio.
        Usa um Recognizer dedicado com limiar levemente elevado anti-eco e pausas curtas.
        """
        barge_rec = sr.Recognizer()
        barge_rec.dynamic_energy_threshold = False
        barge_rec.energy_threshold = max(410.0, self.base_calibrated_threshold * 1.15)
        barge_rec.pause_threshold = 0.55
        barge_rec.non_speaking_duration = 0.25

        try:
            with sr.Microphone(device_index=self.mic_index) as source:
                dbg.debug(
                    "MIC",
                    "[BARGE_IN] Monitor de voz durante leitura iniciado",
                    energy_threshold=round(barge_rec.energy_threshold, 1),
                )
                while not stop_event.is_set():
                    try:
                        audio_data = barge_rec.listen(
                            source,
                            timeout=0.55,
                            phrase_time_limit=2.4,
                        )
                    except sr.WaitTimeoutError:
                        continue
                    except Exception as listen_exc:
                        if not stop_event.is_set():
                            dbg.debug("MIC", f"[BARGE_IN] Aviso na captura durante TTS: {listen_exc}")
                        break

                    if stop_event.is_set():
                        break

                    alts = self.transcribe_audio_with_alternatives(audio_data, context_tag="BARGE_IN")
                    if not alts or stop_event.is_set():
                        continue

                    match = self.detect_barge_in_command(alts, spoken_text=spoken_text)
                    if match and not stop_event.is_set():
                        action, matched_text = match
                        dbg.info(
                            "MIC",
                            f"[BARGE_IN] Comando '{action.upper()}' reconhecido durante TTS!",
                            transcript=matched_text,
                        )
                        try:
                            on_action(action, matched_text)
                        finally:
                            stop_event.set()
                        break
        except Exception as exc:
            dbg.warn("MIC", f"[BARGE_IN] Não foi possível abrir microfone paralelo durante TTS: {exc}")
        finally:
            dbg.debug("MIC", "[BARGE_IN] Monitor encerrado e stream liberado")
