# Sonora

Painel web local para **baixar música e converter para WAV** com qualidade de estúdio - fila com progresso, normalização de volume, tags ID3, capa embutida e biblioteca com player.

![Painel do Sonora](docs/painel.png)

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-blue">
  <img alt="Flask" src="https://img.shields.io/badge/Flask-3.x-000000">
  <img alt="FFmpeg" src="https://img.shields.io/badge/FFmpeg-necess%C3%A1rio-007808">
  <img alt="Licença" src="https://img.shields.io/badge/licen%C3%A7a-MIT-green">
</p>

> Roda localmente em `http://127.0.0.1:8770`. Nada sai da sua máquina além dos downloads em si.

---

## Teste rápido (Windows)

1. Baixe ou clone este repositório.
2. Execute **`INSTALAR.bat`** (duplo clique). Ele cria o `.venv`, instala as dependências e abre o painel.
3. Nas próximas vezes, use **`Abrir Sonora.vbs`** para abrir sem janela de console.

**Pré-requisitos:**

| Item | Necessário? | Observação |
|---|---|---|
| Python 3.10+ | Sim | Marque **Add Python to PATH** no instalador |
| FFmpeg | Sim | `winget install Gyan.FFmpeg` ou [builds do gyan.dev](https://www.gyan.dev/ffmpeg/builds/) |
| Internet | Só para baixar | Arquivos locais funcionam offline |

O `ffmpeg`/`ffprobe` podem ficar no PATH ou em `tools/ffmpeg/bin/` dentro do projeto.

---

## O que ele faz

- **Baixa** de YouTube, SoundCloud, Bandcamp e outros sites suportados pelo `yt-dlp`.
- **Busca por nome** quando você não tem o link (`ytsearch1:`).
- **Aceita arquivo local** em qualquer formato que o FFmpeg leia (FLAC, MP3, M4A, WAV, WEBM...).
- **Converte para WAV PCM**: 16-bit, 24-bit ou 32-bit float.
- **Sample rate**: 44,1 kHz, 48 kHz ou 96 kHz; mono ou estéreo.
- **Normaliza volume** com EBU R128 em duas passadas (`-14 LUFS`, true peak `-1.5 dBTP`).
- **Remove silêncio** do início/fim e aplica **fade in/out** opcional.
- **Tags ID3** no WAV (título, artista, álbum, ano, comentário) e **capa embutida** + `.jpg` ao lado.
- **Fila com progresso em tempo real**, histórico e downloads de playlist.
- **Biblioteca** com busca, player e exclusão de arquivos.

---

## Qualidade de áudio

| Opção | Quando usar |
|---|---|
| **16-bit** | Compatibilidade máxima (padrão de CD). Usa dither triangular HP ao reamostrar. |
| **24-bit** | Padrão recomendado para edição e masterização. |
| **32-bit float** | Processamento pesado; arquivos maiores, sem clipping interno. |

- A normalização é feita em **duas passadas**: primeiro mede, depois aplica os valores medidos. Isso evita bombeamento e mantém os picos sob controle.
- Se o build do FFmpeg tiver **libsoxr**, o reampler usa soxr em precisão 28; senão cai para o `swr` nativo.
- WAV não tem compressão: um arquivo 24-bit/48 kHz estéreo fica em torno de **17 MB por minuto**. É o esperado.

---

## Como usar o painel

1. **Fonte**: cole um link por linha, um caminho local ou o nome da música.
2. **Qualidade WAV**: escolha profundidade, sample rate, canais, fade e normalização.
3. **Baixar e converter**: o item entra na fila e o progresso aparece na hora.
4. **Biblioteca**: ouça, filtre ou apague. O botão **Pasta** abre a pasta `wav/`.

Playlists: marque **Baixar playlist inteira** antes de colar o link da playlist.

---

## Linha de comando

O `baixar.py` também funciona sozinho:

```bat
python baixar.py "https://www.youtube.com/watch?v=..." --bit-depth 24 --sample-rate 48000
python baixar.py "nome da musica" --out "D:\Musica"
python baixar.py --playlist "https://www.youtube.com/playlist?list=..."
python baixar.py "C:\Musica\faixa.flac" --bit-depth 32 --sample-rate 96000
```

Opções:

| Opção | Padrão | Descrição |
|---|---|---|
| `--bit-depth` | `24` | `16`, `24` ou `32` (float) |
| `--sample-rate` | `48000` | `44100`, `48000` ou `96000` |
| `--mono` | desligado | Converte para mono |
| `--no-normalize` | desligado | Desliga a normalização EBU R128 |
| `--trim` | desligado | Remove silêncio do início/fim |
| `--fade` | `0` | Fade in/out em segundos |
| `--playlist` | desligado | Baixa a playlist inteira |
| `--out` | `wav/` | Pasta de saída |

---

## Estrutura

```
SONORA/
├─ app.py               # painel Flask + UI
├─ baixar.py            # download, conversão, tags e CLI
├─ requirements.txt
├─ INSTALAR.bat         # instala e abre
├─ Abrir Sonora.vbs     # abre sem console
├─ docs/
│  └─ painel.png
├─ wav/                 # arquivos gerados (ignorado no git)
└─ temp/                # downloads temporários (ignorado no git)
```

---

## Perguntas frequentes

**O YouTube bloqueou o download / pediu login.**
Exporte os cookies do navegador no formato Netscape e salve como `cookies.txt` na pasta do projeto. O `yt-dlp` passa a usá-los automaticamente.

**FFmpeg não encontrado.**
Instale com `winget install Gyan.FFmpeg` e reabra o terminal, ou coloque `ffmpeg.exe`/`ffprobe.exe` em `tools/ffmpeg/bin/`.

**Onde ficam os arquivos?**
Em `wav/`, ao lado do `app.py`. Use o botão **Pasta** no painel.

**A conversão demora.**
A normalização em duas passadas lê o arquivo duas vezes. Em músicas longas isso é normal.

**Posso baixar playlists?**
Sim. Marque a opção ou use `--playlist` na CLI.

---

## Aviso

Use apenas com conteúdo que você tem direito de baixar e converter. Respeite os termos de uso das plataformas e os direitos dos artistas.

## Licença

MIT - veja [LICENSE](LICENSE).
