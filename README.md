# Astra Router · Modelo 34

**[Download for Windows x64 · Baixar para Windows x64 (ZIP, 146 MiB)](https://github.com/nilcineibz-coder/Astra-Router-34/releases/download/v34.0.0/Astra34-Windows-x64.zip)** · [Release & SHA-256](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v34.0.0) · [Quick start / Tutorial (EN, PT-BR)](https://youtu.be/6-rjNdESelo)

Astra is an open-source PCB autorouter for EasyEDA Pro and the KiCad DSN/SES workflow. Try the two-layer PIC Programmer board included in the ZIP. Extract the whole archive, keep `_internal` beside `Astra34.exe` and open the executable. No separate Python or Rust installation is required.

O Astra é um roteador de placas de código aberto para EasyEDA Pro e para o fluxo DSN/SES do KiCad. Experimente a placa de duas camadas que acompanha o ZIP. Extraia o pacote inteiro, mantenha a pasta `_internal` ao lado de `Astra34.exe` e abra o programa. O pacote já inclui o necessário para rodar sem instalar Python ou Rust.

[Portable build · Versão portátil](PORTABLE.md) · CPU · SciPy · Unsigned executable / Executável sem assinatura digital

**[Manual de operação em português](docs/manual-pt-BR.md)** · **[English operator’s manual](docs/manual-en.md)**

[![Astra 34 with the PIC Programmer board before routing. Watch the tutorial.](docs/images/board.png)](https://youtu.be/6-rjNdESelo)

## Mission · Missão

**English** — Our mission is to help PCB designers route more connections while respecting design rules and keeping traces easy to follow. Astra automates the search for paths and leaves designers free to review and refine the layout by hand.

**Português** — Nossa missão é ajudar quem projeta placas de circuito impresso a completar mais ligações, respeitar as regras de projeto e manter o traçado fácil de acompanhar. O Astra automatiza a busca por caminhos e deixa o projetista livre para revisar e ajustar as trilhas à mão.

## Sobre o Astra

O Astra é um roteador topológico de placas de circuito impresso. Ele abre projetos do EasyEDA Pro e arquivos Specctra DSN, procura caminhos entre os terminais e transforma esses caminhos em trilhas e vias. O operador pode acompanhar a busca, retomar um checkpoint validado e ajustar o traçado manualmente.

Esta é a versão final do **Modelo 34**, derivada do [WeaveEngine 1.0.2](https://github.com/c28ba/WeaveEngine). O núcleo de cálculo usa Rust. A interface e a coordenação da busca usam Python e PySide6.

## ☕ Um café para quem desenvolve o Astra

Se o Astra ajudou você a terminar uma placa ou poupou algumas horas de trabalho, que tal me pagar um café? A contribuição é voluntária. Obrigado por usar o Astra e por compartilhar suas experiências com o projeto!

No aplicativo, abra **Doações** e clique em **Copiar chave Pix**. No seu banco, escolha Pix por chave aleatória, cole a chave e confira o destinatário. Você escolhe o valor. O Astra apenas copia a chave e não realiza pagamentos.

## Como o Modelo 34 trabalha

1. O motor identifica quais grupos de cobre da mesma rede ainda precisam de conexão. Ele pode aproveitar cobre já conectado para alcançar os terminais pendentes.
2. A busca escolhe passagens e camadas. Quando o mesmo conflito físico se repete, o custo temporário daquela passagem aumenta para a rede afetada.
3. Antes de retirar uma ligação, o motor tenta ajustar segmentos, pequenos grupos de trilhas e vias móveis. A verificação elétrica decide quais propostas podem ser preservadas.
4. A humanização procura reduzir curvas e organizar os trechos paralelos, preservando a conectividade validada.

## Executar pelo código-fonte no Windows

Use Python 3.12 de 64 bits, Rust com a ferramenta Cargo, Visual Studio Build Tools com suporte a C++ e o Windows SDK. Abra o PowerShell na raiz do projeto, em um ambiente com as ferramentas de compilação disponíveis. Os comandos abaixo compilam o núcleo para a instalação local.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
$env:PYO3_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
cargo build --release --locked --manifest-path rust\weaveengine_core\Cargo.toml --target-dir build34
Copy-Item -LiteralPath .\build34\release\_core.dll -Destination .\weaveengine\_core.pyd
.\.venv\Scripts\python.exe main.py
```

Para experimentar com uma placa de demonstração, abra `boards/pic-programmer/pic-programmer.dsn`. Os [exemplos de placas](boards/README.md) incluem os projetos de referência e suas licenças. O script auxiliar `compilar34.ps1` contém caminhos específicos do ambiente de desenvolvimento original. Prefira os comandos acima em uma máquina nova.

**Antes de fabricar**, confira as ligações pendentes, refaça o preenchimento dos planos e execute a verificação das regras de projeto (DRC) no editor de origem. A validação interna do Astra cobre a geometria que o roteador avaliou.

## Integração opcional com assistentes

O serviço MCP permite consultar o estado da placa e avaliar propostas de edição. Para instalar as dependências locais e preparar as pastas de trabalho, execute os comandos abaixo.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp30.txt
New-Item -ItemType Directory -Force -Path '_migracao','Clientes MCP','Placas MCP','Resultados MCP'
Copy-Item -LiteralPath .\claude-astra34.example.json -Destination .\claude-astra34.json
.\.venv\Scripts\python.exe controle_mcp30.py
```

O painel gerencia o serviço HTTP local em `127.0.0.1:18734`. Para usar o OpenCode pelo aplicativo, consulte [IA ao vivo](docs/IA-AO-VIVO.md). O [guia de comandos e matemática](GUIA_IA_ASTRA30.md) explica as ferramentas e os parâmetros. Use cópias autorizadas das placas e confira quais dados o cliente envia ao provedor de IA.

## Verificação rápida

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_precision32.py tests/test_feedback34.py tests/test_local34.py tests/test_via34.py tests/test_dynamic33.py tests/test_copper33.py
```

Os projetos privados usados durante o desenvolvimento, os históricos de execução, os checkpoints e os binários locais ficam fora deste repositório. Alguns testes de integração dependem de arquivos privados e são pulados quando esses arquivos estão ausentes.

## Créditos e licença

O Astra mantém a [licença GNU GPL versão 3 ou posterior](LICENSE) do WeaveEngine. Consulte o [README original](README-WeaveEngine.md) e a [descrição da arquitetura topológica](docs/design.md). A adaptação do Cypress conserva o [aviso de atribuição](docs/Cypress-NOTICE.txt) e a [licença Apache 2.0](docs/Cypress-LICENSE.txt). Os projetos de demonstração mantêm as respectivas licenças.
