# Astra Router · Modelo 41

**[Baixar o Astra 41 para Windows x64 · Download Astra 41 for Windows x64 (ZIP)](https://github.com/nilcineibz-coder/Astra-Router-34/releases/download/v41.0.0/Astra41-Windows-x64.zip)** · [Notas da versão e SHA-256 · Release notes and SHA-256](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v41.0.0)

O Astra é um roteador de placas de código aberto para EasyEDA Pro e para o fluxo DSN/SES do KiCad. Extraia todo o ZIP e abra `Astra41.exe` com a pasta `_internal` ao lado. O pacote inclui a placa de demonstração PIC Programmer e dispensa a instalação de Python ou Rust.

No roteamento por fases do EasyEDA Pro, o [Modo completude](docs/manual-pt-BR.md#modo-completude) tenta recuperar uma ligação por vez. Em **Metas e fases**, ajuste o tempo sem novas ligações validadas (padrão de **15 minutos**) e escolha se o Astra deve pedir confirmação ou iniciar a recuperação automaticamente.

Astra is an open-source PCB autorouter for EasyEDA Pro and the KiCad DSN/SES workflow. Extract the entire ZIP and open `Astra41.exe` with the `_internal` folder beside it. The package includes the PIC Programmer demo board and runs without a separate Python or Rust installation.

In phased routing for EasyEDA Pro, [Completion mode](docs/manual-en.md#completion-mode) targets one missing connection at a time. Under **Metas e fases**, set how long to wait without a new validated connection (default **15 minutes**) and choose whether Astra should ask first or start recovery automatically.

[Portable build · Versão portátil](PORTABLE.md) · CPU · SciPy · Unsigned executable / Executável sem assinatura digital

**[Manual de operação em português](docs/manual-pt-BR.md)** · **[English operator’s manual](docs/manual-en.md)**

**Histórico · Archive** · [Astra 34 para Windows · Previous Windows release](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v34.0.0) · [Tutorial do Astra 34 · Astra 34 video tutorial (EN, PT-BR)](https://youtu.be/6-rjNdESelo)

[![Astra 34 with the PIC Programmer board before routing. Watch the tutorial.](docs/images/board.png)](https://youtu.be/6-rjNdESelo)

## Mission · Missão

**English** — Our mission is to help PCB designers route more connections while respecting design rules and keeping traces easy to follow. Astra automates the search for paths and leaves designers free to review and refine the layout by hand.

**Português** — Nossa missão é ajudar quem projeta placas de circuito impresso a completar mais ligações, respeitar as regras de projeto e manter o traçado fácil de acompanhar. O Astra automatiza a busca por caminhos e deixa o projetista livre para revisar e ajustar as trilhas à mão.

## Sobre o Astra

O Astra é um roteador topológico de placas de circuito impresso. Ele abre projetos do EasyEDA Pro e arquivos Specctra DSN, procura caminhos entre os terminais e transforma esses caminhos em trilhas e vias. O operador pode acompanhar a busca, retomar um checkpoint validado e ajustar o traçado manualmente.

O **Modelo 41** deriva do [WeaveEngine 1.0.2](https://github.com/c28ba/WeaveEngine). O núcleo de cálculo usa Rust. A interface e a coordenação da busca usam Python e PySide6.

## ☕ Um café para quem desenvolve o Astra

Se o Astra ajudou você a terminar uma placa ou poupou algumas horas de trabalho, que tal me pagar um café? A contribuição é voluntária. Obrigado por usar o Astra e por compartilhar suas experiências com o projeto!

No aplicativo, abra **Doações** e clique em **Copiar chave Pix**. No seu banco, escolha Pix por chave aleatória, cole a chave e confira o destinatário. Você escolhe o valor. O Astra apenas copia a chave e não realiza pagamentos.

## Como o Modelo 41 trabalha

1. O motor identifica quais grupos de cobre da mesma rede ainda precisam de conexão. Ele pode aproveitar cobre já conectado para alcançar os terminais pendentes.
2. A busca escolhe passagens e camadas. Quando o mesmo conflito físico se repete, o custo temporário daquela passagem aumenta para a rede afetada.
3. Antes de retirar uma ligação, o motor tenta ajustar segmentos, pequenos grupos de trilhas e vias móveis. A verificação elétrica decide quais propostas podem ser preservadas.
4. Se o avanço desacelerar, o **Modo completude** pode iniciar a recuperação intensiva no tempo restante da busca. Por padrão, pede confirmação ao operador.
5. A humanização procura reduzir curvas e organizar os trechos paralelos, preservando a conectividade validada.

## Executar pelo código-fonte no Windows

Use Python 3.12 de 64 bits, Rust com a ferramenta Cargo, Visual Studio Build Tools com suporte a C++ e o Windows SDK. Abra o PowerShell na raiz do projeto, em um ambiente com as ferramentas de compilação disponíveis. Os comandos abaixo compilam o núcleo para a instalação local.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
$env:PYO3_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
cargo build --release --locked --manifest-path rust\weaveengine_core\Cargo.toml --target-dir build41
Copy-Item -LiteralPath .\build41\release\_core.dll -Destination .\weaveengine\_core.pyd
.\.venv\Scripts\python.exe main.py
```

Para experimentar com uma placa de demonstração, abra `boards/pic-programmer/pic-programmer.dsn`. Os [exemplos de placas](boards/README.md) incluem os projetos de referência e suas licenças. O script auxiliar `compilar34.ps1` contém caminhos específicos do ambiente de desenvolvimento original. Prefira os comandos acima em uma máquina nova.

**Antes de fabricar**, confira as ligações pendentes, refaça o preenchimento dos planos e execute a verificação das regras de projeto (DRC) no editor de origem. A validação interna do Astra cobre a geometria que o roteador avaliou.

## Integração opcional com assistentes

O serviço MCP permite consultar o estado da placa e avaliar propostas de edição. Para instalar as dependências locais e preparar as pastas de trabalho, execute os comandos abaixo.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp30.txt
New-Item -ItemType Directory -Force -Path '_migracao','Clientes MCP','Placas MCP','Resultados MCP'
Copy-Item -LiteralPath .\claude-astra41.example.json -Destination .\claude-astra41.json
.\.venv\Scripts\python.exe controle_mcp30.py
```

O painel gerencia o serviço HTTP local em `127.0.0.1:18741`. Para usar o OpenCode pelo aplicativo, consulte [IA ao vivo](docs/IA-AO-VIVO.md). O [guia de comandos e matemática](GUIA_IA_ASTRA30.md) explica as ferramentas e os parâmetros. Use cópias autorizadas das placas e confira quais dados o cliente envia ao provedor de IA.

## Verificação rápida

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_saturation41.py tests/test_completion_run41.py tests/test_completion_ui41.py tests/test_precision32.py tests/test_feedback34.py tests/test_local34.py tests/test_via34.py tests/test_dynamic33.py tests/test_copper33.py
```

Os projetos privados usados durante o desenvolvimento, os históricos de execução, os checkpoints e os binários locais ficam fora deste repositório. Alguns testes de integração dependem de arquivos privados e são pulados quando esses arquivos estão ausentes.

## Créditos e licença

O Astra mantém a [licença GNU GPL versão 3 ou posterior](LICENSE) do WeaveEngine. Consulte o [README original](README-WeaveEngine.md) e a [descrição da arquitetura topológica](docs/design.md). A adaptação do Cypress conserva o [aviso de atribuição](docs/Cypress-NOTICE.txt) e a [licença Apache 2.0](docs/Cypress-LICENSE.txt). Os projetos de demonstração mantêm as respectivas licenças.
