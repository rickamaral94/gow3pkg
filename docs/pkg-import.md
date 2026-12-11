# Importar PKG de PS4 — notas técnicas (fork gow3pkg)

## Ponto de partida

- Destino: `rickamaral94/gow3pkg` estava vazio (sem commits) em 2026-12-11.
- Base: `zFitness/gow3_android`, branch `arm`, commit
  **`56e804d1ef3e108257b94c51b6f7fb204930a244`** (o mesmo da revisão consultada; a branch não
  tinha avançado). O destino foi inicializado com o histórico completo dessa branch: autores,
  `LICENSE` (GPL-2.0), créditos do README e `.gitmodules` (FEX, LibAtrac9, imgui, xbyak, miniz,
  magic_enum, FSR-Vulkan) preservados.

## Onde a mudança entra

Cadeia que o usuário abre no nixport: `packaging/arm-linux/port.json` (entrada `launcher`,
`AppRun launcher`) → `AppRun` → `entry.sh launcher` → `launcher/spartanport_launcher_win.py`
(Tkinter, padrão; o launcher Rust só é usado com `launcher=rust` no ini e **não** tem o botão).

- Botão **Importar PKG de PS4…** na barra inferior (todas as páginas) e na página **Jogo**.
- Seletor: `scripts/nixport_host.py` → `pick_file(initial='/sdcard/Download', extensions=['pkg'])`
  (seletor de toque do host); fora do nixport, o diálogo Tk com filtro `*.pkg`.
- O caminho devolvido é aberto e lido (4 bytes) antes de qualquer coisa
  (`readable_package`, que também tenta a grafia `/sdcard/` ↔ `/storage/emulated/0/`). Se não
  puder ser lido na sessão, a mensagem diz isso e nada muda.
- O ZIP instalado pelo nixport continua sendo só o pacote do port; o PKG do jogo é escolhido
  dentro do launcher.

## Leitor de PKG

`scripts/ps4_pkg.py`, escrito para este fork a partir dos layouts públicos (PS4 developer wiki:
"PKG files", "PFS"), licença GPL-2.0-or-later (a mesma do projeto). Python puro com `struct` e
`zlib` da biblioteca padrão: roda no `python3.13` da rootfs ARM64 do nixport sem nenhum módulo
extra (o `build.sh` importa o leitor só com a árvore do programa, `python3 -I`, para provar isso).

Alternativas descartadas: LibOrbisPkg (C#/.NET, não roda na rootfs do port) e o extrator de
PKG do shadPS4 (C++ GPL, mas o caminho de extração depende de chaves de descriptografia, que
este fork não inclui nem distribui).

O que ele lê: cabeçalho (`7F 43 4E 54`, big-endian, offsets/tamanhos de 64 bits conferidos
contra o tamanho do arquivo), content id, tipo/flags de conteúdo, tabela de entradas,
`param.sfo` (Title ID, CATEGORY `gd`/`gp`/`ac`, APP_VER, TITLE), as entradas em claro de
`sce_sys` (ícones, `pic1.png`, `trophy/trophyNN.trp`, …) e a imagem PFS: sem assinatura ou
assinada, ponteiros de 32 ou 64 bits, blocos diretos e indiretos simples/duplos/triplos, e a
imagem interna `pfs_image.dat` em formato PFSC (blocos armazenados ou zlib), lida por bloco,
nunca descompactada inteira.

O que ele recusa, com motivo: PKG de PS3 (`7F 50 4B 47`), arquivo que não é PKG, arquivo
truncado/corrompido, nome de arquivo inseguro (`..`, `/`, `\0`) e **PFS criptografado**
(bit 0x4 do modo). Pacotes de varejo e a maioria dos fake PKG têm o PFS criptografado; lê-los
exige chaves, que ficam fora do repositório e dos artefatos. Nesses casos o leitor ainda
identifica título, tipo e versão pelo `param.sfo` (que fica em claro) e a interface explica a
alternativa: extrair com ferramentas próprias e usar o fluxo por pasta.

## Etapas da importação (`scripts/pkg_import.py`)

| Etapa | O que faz | Falha típica |
|---|---|---|
| leitura | cabeçalho, `param.sfo`, árvore PFS; título reconhecido pelo port (perfis em `patches/*.xml`: CUSA01623, CUSA01715, CUSA01720, CUSA01740); jogo-base primeiro; update só sobre base do mesmo Title ID | PS3, outro título, criptografado, truncado, DLC, update sem base |
| espaço | soma dos arquivos + 256 MB contra o espaço livre de `home/gport/games` | sem espaço |
| extração | blocos de 4 MiB para `games/.staging-*`, offsets de 64 bits, `fsync` por arquivo, caminhos sempre dentro da pasta de destino, cancelável entre blocos | E/S, cancelamento |
| verificação | a mesma checagem do botão Jogar (`missing_game_files`: `eboot.bin`, `sce_sys/param.sfo`, `sce_module/libc.prx`, `sce_module/libSceFios2.prx`; update: `eboot.bin`, `param.sfo`) e `param.sfo` extraído = o do pacote | dump incompleto |
| preparação | a mesma preparação do `run.py`: `prepare.py`, `link_libc.py`, `link_modules.py` numa pasta temporária; update sobre a visão de `game_update.py` | `eboot.bin` com SELF criptografado, módulos que o runtime não liga |
| ativação | troca atômica da pasta `games/<TITLE_ID>/<base\|update>` e gravação de `settings.json` + `spartanport.ini` (`game_dir`/`update_dir`); a pasta anterior só é apagada depois; volta se a gravação falhar | sem permissão de escrita |

Saves (`home/gport/user`) e configurações nunca são tocados antes da ativação. Restos de uma
tentativa interrompida (`.staging-*`, `.prepare-*`) são removidos na próxima; uma pasta movida
por uma ativação interrompida (`.previous-*`) é devolvida. Uma trava (`games/.import.lock`)
impede duas importações simultâneas; trava de processo morto é ignorada.

Log: `home/gport/logs/pkg_import.log` (também listado em `port.json`).

## Variantes verificadas

Todas com **pacotes sintéticos** gerados por `tests/synthetic_pkg.py` (sem dados de jogo, sem
chaves). Nenhum PKG comercial foi usado.

| Variante (sintética) | Leitura | Extração | Preparação | Boot |
|---|---|---|---|---|
| Jogo-base, PFS externo com `pfs_image.dat` PFSC (zlib) → PFS interno, 4 KiB, sem assinatura, ponteiros 32 bits | OK | OK, byte a byte | OK (`prepare.py`, `link_libc.py`, `link_modules.py`) | não se aplica (sem jogo) |
| Idem com PFS externo assinado e/ou ponteiros 64 bits (4 combinações) | OK | OK | OK | não se aplica |
| PFS sem PFSC (arquivos direto no `uroot`), 4 combinações | OK | OK | OK | não se aplica |
| Arquivo de 600 KB com blocos indiretos duplos (assinado, 64 bits) | OK | OK | — | — |
| Title IDs CUSA01623, CUSA01715 (referências) e CUSA01740 | OK | OK | OK | não se aplica |
| Atualização (`gp`) sobre base instalada do mesmo Title ID | OK | OK | OK sobre a visão de `game_update.py` | não se aplica |
| Atualização sem base / de outro Title ID | recusada | — | — | — |
| PFS criptografado (bit de modo 0x4) | identificado e recusado | — | — | — |
| PKG de PS3, arquivo aleatório, PKG truncado (4 pontos de corte) | recusado | — | — | — |
| Outro título (CUSA99999), DLC (`ac`) | recusado | — | — | — |
| `eboot.bin` com segmento SELF marcado criptografado | OK | OK | **falha em `prepare.py`**, informada; instalação anterior mantida | — |
| Falta `sce_module/libSceFios2.prx` | OK | OK | falha na verificação | — |
| Nome de arquivo inseguro no PFS | recusado | — | — | — |

## Testes

- `python3 -m unittest discover -s tests` — inclui `tests/test_pkg_import.py` (20 testes: leitor,
  importação pela mesma função do botão `import_game_package`, inválidos/truncados, cancelamento
  e nova tentativa, recuperação de interrupção, rollback da ativação, update, sem espaço,
  regressão do fluxo por pasta).
- A UI Tk real foi dirigida sob Xvfb com um PKG sintético de 96 MB: recusa de PS3, cancelamento
  a 33% da extração (nada alterado, sem restos), nova tentativa até o fim, e reabertura do
  launcher com o jogo já selecionado e **JOGAR** habilitado.

## Pendente no Odin 2 Portal Pro

Sem aparelho e sem cópia própria do jogo neste ambiente, **nada foi executado no Odin**:

1. importação do zip do port no nixport e abertura do launcher Tkinter;
2. `nxp-port pick-file --ext pkg`: se o seletor do host aceita o filtro `.pkg` e se o caminho
   devolvido de `Download/` é legível na sessão (o launcher testa e avisa se não for);
3. leitura de um PKG real (CUSA01623/CUSA01715): espera-se recusa por PFS criptografado na
   maioria dos pacotes; só PKG com PFS em claro passa da leitura;
4. extração/preparação/boot de um jogo real importado e repetição após reabrir o port.
