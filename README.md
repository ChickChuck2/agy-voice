# AGY-Voice v2.0 — Controle Local e Remoto por Voz para Antigravity IDE

Framework completo para controlar o **Antigravity IDE** por voz tanto **localmente no PC Windows** (Hands-Free via microfone físico + efeitos sonoros + Edge-TTS) quanto **de longe pela internet / celular** (`agy-voice.vercel.app` e servidor **CasaOS**).

---

## Arquitetura do Projeto

```text
agy-voice/
├── service/                  # PARTE 1: Serviço Local do PC Windows (Microfone + CDP :9000 + Sync)
│   ├── main.py               # Orquestrador de voz local + fila de comandos remotos
│   ├── remote_sync.py        # Ponte Firebase Firestore + Servidor HTTP LAN (:8092)
│   ├── cdp_bridge.py         # Injeção instantânea (<5ms) no chat do Antigravity IDE
│   ├── chat_watcher.py       # Leitor incremental O(1) do transcript.jsonl
│   ├── voice_listener.py     # Captura contínua com threshold fixo e confirmação de 3.2s
│   ├── audio_feedback.py     # Efeitos sonoros WAV + Voz Neural pt-BR-AntonioNeural
│   └── logger.py             # Sistema de Debug Logs 100% detalhado
├── backend/                  # PARTE 2: Backend FastAPI (Roda no CasaOS e na Vercel Serverless)
│   ├── main.py               # Rotas /api/status, /api/chat/send, /api/chat/action, /api/stream-status
│   ├── firebase_service.py   # Ponte Firestore REST (Zero SDK, HTTP nativo)
│   └── storage.py            # Configurações e atalhos rápidos
├── static/                   # PARTE 3: Cockpit Web Neural (Desktop & Mobile)
│   ├── index.html            # Painel com Orbe de Voz Remota, Status do PC/IDE e Chat Ao Vivo
│   ├── css/style.css         # Estilo Dark Cockpit Responsivo
│   └── js/app.js             # Web Speech API (STT/TTS no navegador) + SSE/Polling
├── api/index.py              # Entrypoint Serverless para a Vercel
├── vercel.json               # Configuração de deploy para agy-voice.vercel.app
├── Dockerfile                # Imagem Docker para o CasaOS (:8091)
├── docker-compose.yml        # Orquestração Docker + metadados x-casaos
├── copiar-servidor.bat       # Deploy de 1 clique via Robocopy para \\linux\root\DATA\AppData\agy-voice
└── infos.md                  # Credenciais e instruções de deploy no servidor CasaOS
```

---

## Como Usar

### 1. No Computador Windows (onde roda o Antigravity IDE)
- **Modo Debug (com janela de logs coloridos)**: Execute `run_voice.bat`
- **Modo Invisível (inicia sozinho com o Windows)**: Execute `run_voice_startup.vbs` (atalho na Área de Trabalho e pasta Startup).

### 2. Na Vercel (`agy-voice.vercel.app`)
```bash
vercel --prod
```

### 3. No Servidor CasaOS (`\\linux`)
1. Execute `copiar-servidor.bat` no Windows.
2. Suba o container no servidor:
   ```bash
   ssh carlos@linux "cd /DATA/AppData/agy-voice && echo 1905 | sudo -S docker compose up -d --build"
   ```
3. Acesse `http://linux:8091`.
