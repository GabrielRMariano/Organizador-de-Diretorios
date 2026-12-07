# Organizador de Backups por Disco

Aplicação em Python com interface gráfica para Windows criada para distribuir e organizar automaticamente pastas e arquivos compactados de backup em **ordem crescente de numeração (`1` a `1000`) proporcionalmente à capacidade/espaço disponível em GB dos 5 HDs**, equilibrando o peso real para nenhum disco lotar.

---

## Regras de Organização Proporcional (`1` a `1000`)

Em vez de usar faixas estáticas que poderiam lotar um HD e deixar outro vazio, o balanceador (`balancer.py`) mede o tamanho real em GB de todos os backups e o orçamento livre real de cada um dos 5 HDs, calculando automaticamente os pontos de corte contíguos em ordem crescente:

| Disco / Destino | Critério de Distribuição (Ordem Crescente) | Exemplos |
| :--- | :--- | :--- |
| **Backup 01** | `1ª faixa proporcional` (início de `1..1000`, proporcional ao GB do HD 01) | `Backup - 0021`, `Backup - 0058.rar` |
| **Backup 02** | `2ª faixa proporcional` (sequência crescente proporcional ao GB do HD 02) | `Backup - 0261`, `Backup 0318` |
| **Backup 03** | `3ª faixa proporcional` (sequência crescente proporcional ao GB do HD 03) | `Backup - 0480`, `Backup - 0590 Setor Administrativo` |
| **Backup 04** | `4ª faixa proporcional` (sequência crescente proporcional ao GB do HD 04) | `0737`, `backup - 0679`, `Backup - 0775` |
| **Backup 05** | `5ª faixa proporcional` (final até `1000`) **+ Não numerados / fora de `1–1000`** | `Backup - 0980 (RECEPCAO)`, `Backup - Servidor`, `Backup - LAB-01` |

> O peso já ocupado pelos backups **não numerados** no **Backup 05** é descontado automaticamente no cálculo proporcional para que todos os 5 HDs terminem com percentual de ocupação equilibrado. Após clicar em **1. Simular Organização**, a tela e o relatório `.txt` mostram exatamente qual faixa numérica (`Máquinas X a Y`) ficou atribuída a cada HD.

---

## Funcionalidades Principais

- **Permissão de Administrador Segura (UAC)**:
  - Ao iniciar (tanto pelo `OrganizaBackups.exe` quanto via `python main.py`), solicita automaticamente elevação de Administrador via `ShellExecuteExW` (`runas`) monitorando se a nova janela iniciou com sucesso antes de encerrar o processo inicial.
  - Se aberto a partir de pasta de rede ou unidade mapeada, copia automaticamente o executável para pasta pública local antes de elevar (evitando que o aplicativo feche por perda de mapeamento de rede na conta Administrador).
  - Caso o usuário recuse o UAC, o programa **não fecha** — permanece aberto com aviso e botão para solicitar permissão de Administrador a qualquer momento.
- **Gestão Inteligente para HDs Cheios**:
  - Exibe em tempo real o espaço livre e percentual de uso de cada HD, além do balanço previsto (`Saindo`, `Entrando` e `Livre Final Previsto`).
  - **Esvaziamento prioritário em múltiplas rodadas**: prioriza retirar primeiro os backups fora de lugar que estão ocupando HDs cheios antes de mover novos backups para esses HDs.
  - **Manobra automática anti-impasse (Swap Staging)**: se dois HDs cheios precisarem trocar backups entre si, utiliza automaticamente uma área temporária segura (`.organiza_staging_temp`) em outro HD com espaço livre para destravar a transferência e remove a pasta temporária ao concluir.
  - **Nunca divide pastas pela metade**: valida o espaço líquido + pico + margem de segurança do HD para a pasta inteira antes de iniciar; se um HD realmente esgotar sua capacidade física total, mantém os backups excedentes 100% intactos no HD de origem e registra no relatório.
- **Reconhecimento Automático dos Discos Locais**:
  - Identifica automaticamente os discos `Backup 01` a `Backup 05` no computador onde é executado por meio dos compartilhamentos locais do Windows (`LanmanServer\Shares`), rótulos de volume das unidades montadas (`D:\`, `E:\`, etc.) ou subpastas.
  - Permite conferir ou ajustar manualmente qualquer caminho antes de iniciar.
- **Modo Simulação (Pré-visualização Segura)**:
  - Analisa todos os discos e exibe na tabela exatamente o que será movido ou mesclado, sem alterar nenhum arquivo.
- **Mesclagem Inteligente de Duplicados**:
  - Quando uma pasta ou arquivo já existe no disco de destino (por exemplo, `Backup - 0845` presente em dois discos), o conteúdo é **mesclado**, sobrescrevendo apenas os arquivos cuja data de modificação seja mais recente e preservando arquivos já mais novos no destino.
- **Transferência de Alta Velocidade entre HDs (`fast_io.py`)**:
  - **Motor nativo Win32 (`CopyFileExW` + `MoveFileExW`)**: executa a cópia direto na API nativa do kernel do Windows (sem gargalo de buffers em Python/GIL), preservando metadados em uma única operação e gravando a troca final com `MOVEFILE_WRITE_THROUGH` após conferir o tamanho do temporário `.part_orgtmp`.
  - **I/O Direto sem Buffer (`COPY_FILE_NO_BUFFERING`) para arquivos grandes (`>= 8 MB`)**: mesmo mecanismo do `robocopy /J`, gravando via DMA direto nos setores físicos do HD sem saturar a memória RAM do Windows.
  - **Transferência Paralela entre Pares de HDs Independentes**: quando há transferências entre discos distintos que não colidem (ex.: `Backup 02 -> Backup 01` ao mesmo tempo que `Backup 04 -> Backup 03`), transfere em paralelo dobrando a taxa total sem causar disputa de agulha no mesmo HD.
  - **Pipeline para Milhares de Arquivos Pequenos (`< 512 KB`) + Varredura Paralela**: varre os 5 HDs simultaneamente usando metadados em cache do `os.scandir` (`DirEntry`) e agrupa arquivos pequenos em lotes concorrentes, mantendo arquivos maiores sequenciais e exibindo a velocidade real em **`MB/s`**.
  - Suporte nativo a caminhos longos (`\\?\`), proteção contra loops em junções NTFS, proteção contra arquivos vazios (`0 bytes`) e filtro automático de pastas do Windows (`$RECYCLE.BIN`, `System Volume Information`, etc.).
- **Ferramenta de Tempo Esperado e Medidor de Velocidade (`estimator.py`)**:
  - **Antes de iniciar**: calcula automaticamente o **Tempo Esperado Total** com base no volume exato de bytes que realmente serão copiados (descontando arquivos já atualizados em mesclagens), quantidade de arquivos e paralelismo entre HDs.
  - **Botão "Medir Velocidade / Tempo"**: realiza um teste rápido (`16 MB` sem cache via DMA) entre os HDs configurados para medir a velocidade física real da máquina em `MB/s` e refinar a estimativa de tempo antes de começar.
  - **Durante a transferência (ETA ao vivo)**: painel dedicado exibindo **Tempo Esperado Total**, **Tempo Decorrido**, **Tempo Restante (ETA)** suavizado por janela móvel de velocidade e progresso real por volume (`GB` e `%`).
- **Relatório Automático**:
  - Ao término da organização, gera um arquivo `relatorio_organizacao_AAAAMMDD_HHMMSS.txt` detalhando todos os itens movidos, mesclados e eventuais avisos.

---

## Estrutura Modular do Projeto

```text
Organiza Pastas/
├── main.py                  # Ponto de entrada da aplicação
├── organizador/
│   ├── __init__.py          # Pacote principal
│   ├── admin.py             # Verificação e elevação UAC de Administrador
│   ├── balancer.py          # Divisão proporcional crescente (1 a 1000) por capacidade em GB
│   ├── classifier.py        # Extração do número da máquina (1 a 1000 vs não numerados)
│   ├── config.py            # Constantes, faixas e filtro de arquivos de sistema
│   ├── detector.py          # Detecção automática dos discos Backup 01 a Backup 05
│   ├── estimator.py         # Estimador de tempo esperado e medidor de velocidade real dos HDs
│   ├── fast_io.py           # Motor nativo Win32 (CopyFileExW / MoveFileExW) de alta velocidade
│   ├── gui.py               # Interface gráfica (Tkinter / TTK) com simulação e progresso
│   ├── mover.py             # Varredura, movimentação segura entre discos e mesclagem
│   └── report.py            # Formatação e exportação de relatórios em texto
├── dist/
│   └── OrganizaBackups.exe  # Executável pronto para uso no servidor/PC de backup
├── .gitignore
└── README.md
```

---

## Como Utilizar

### Opção 1: Usando o Executável (`.exe`) no PC de Backups

1. Copie o arquivo `dist/OrganizaBackups.exe` para o computador onde estão conectados os discos de backup.
2. Execute `OrganizaBackups.exe` e confirme a solicitação de **Administrador** do Windows.
3. Confira se os caminhos de **Backup 01** a **Backup 05** foram preenchidos automaticamente (ou clique em **Selecionar...** caso queira ajustar algum disco).
4. Clique em **1. Simular Organização** para revisar na tabela todos os backups que serão movidos ou mesclados.
5. Clique em **2. Organizar Backups Agora** e confirme para iniciar o processo.

### Opção 2: Executando pelo Python

```powershell
python main.py
```

---

## Como Gerar o Executável Novamente

Com o ambiente virtual ativado e o `pyinstaller` instalado:

```powershell
.\.venv\Scripts\pip install pyinstaller
.\.venv\Scripts\pyinstaller --noconfirm --clean --onefile --windowed --name OrganizaBackups main.py
```

O executável atualizado será gerado em `dist/OrganizaBackups.exe`.
