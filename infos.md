# Informações de Deploy — AGY-Voice (CasaOS + Vercel + Serviço Local PC)

## 1. Servidor CasaOS (`\\linux`)

Sempre que o projeto for atualizado, os arquivos da Web/Backend podem ser enviados diretamente para o servidor CasaOS na pasta compartilhada de rede:

- **Caminho de Rede (Samba/Windows)**: `\\linux\root\DATA\AppData\agy-voice`
- **Caminho Local no Linux**: `/DATA/AppData/agy-voice`
- **Script Rápido (1 Clique)**: Execute `copiar-servidor.bat`

### Credenciais de Acesso SSH
- **Comando**: `ssh carlos@linux`
- **Usuário**: `carlos`
- **Senha**: `1905`

### Comandos para Subir / Atualizar o Container no CasaOS
```bash
ssh carlos@linux
cd /DATA/AppData/agy-voice
echo 1905 | sudo -S docker compose up -d --build
```
- **Porta Web no CasaOS**: `http://linux:8091`

---

## 2. Deploy na Nuvem Vercel (`agy-voice.vercel.app`)

O projeto está 100% configurado para rodar Serverless na Vercel via `vercel.json` + `api/index.py`, sincronizando em tempo real com o Firebase Firestore (`testproject-49566`).

```bash
vercel --prod
```

---

## 3. Serviço Local neste Computador Windows (`service/main.py`)

O serviço que escuta o microfone físico deste PC, injeta comandos via CDP (`porta 9000`) no Antigravity IDE e sincroniza as conversas com a nuvem fica na pasta `service/`:

- **Iniciar com Console de Debug (100% Logs)**: Execute `run_voice.bat`
- **Iniciar Silenciosamente em Background**: Execute `run_voice_startup.vbs` (já configurado no Inicializar do Windows)
- **Porta LAN Direta do Serviço Local**: `8092` (permite que o CasaOS na mesma rede entregue comandos em `< 10ms`)
