# Organizador de Backups por Disco

Aplicação em Python com interface gráfica para Windows criada para organizar automaticamente pastas e arquivos compactados de backup entre os discos correspondentes à numeração das máquinas.

---

## Regras de Organização

| Disco / Destino | Faixa de Máquinas | Exemplos |
| :--- | :--- | :--- |
| **Backup 01** | `1` a `250` | `Backup - 0021`, `Backup - 0179`, `Backup - 0058.rar` |
| **Backup 02** | `251` a `500` | `Backup - 0261`, `Backup 0480` |
| **Backup 03** | `501` a `750` | `0737`, `backup - 0679`, `Backup - 0590 Setor Administrativo` |
| **Backup 04** | `751` a `1000` | `Backup - 0775`, `Backup - 0845`, `Backup - 0980 (RECEPCAO)` |
| **Backup 05** | Sem número ou fora de `1–1000` | `Backup - Servidor`, `Notebook_Visitante`, `Backup - LAB-01` |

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
- **Cópia Verificada com SHA-256, `fsync` e Caminhos Longos**:
  - Suporte nativo a caminhos longos do Windows (`\\?\`, acima de 260 caracteres) e proteção contra loops em junções/atalhos NTFS de perfis do Windows.
  - Verificação prévia de espaço livre no disco de destino antes de copiar cada arquivo.
  - Transferência entre discos via arquivo temporário (`.part_orgtmp`), gravação física forçada no disco (`os.fsync`) e **conferência de integridade bit a bit via hash SHA-256** antes de substituir o destino ou remover a origem.
  - Proteção contra arquivos vazios (`0 bytes`) ou truncados para nunca sobrescrever um arquivo íntegro por um arquivo vazio.
  - Pastas e arquivos internos do Windows na raiz dos discos (`$RECYCLE.BIN`, `System Volume Information`, `Recovery`, etc.) são ignorados automaticamente.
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
│   ├── classifier.py        # Extração do número da máquina e classificação por faixa
│   ├── config.py            # Constantes, faixas e filtro de arquivos de sistema
│   ├── detector.py          # Detecção automática dos discos Backup 01 a Backup 05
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
