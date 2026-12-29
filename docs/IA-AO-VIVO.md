# Astra 41 | IA ao vivo e OpenCode

## Ver a placa

Inicie o Astra seguindo o [guia de instalação](../README.md), abra o arquivo em **Placa e progresso** e passe para **IA ao vivo**. A vista mostra o último checkpoint validado. Se a placa ainda estiver sem resultado, aparece o desenho de entrada, com a contagem em branco.

Use a roda do mouse para ampliar e o botão direito para deslocar. É possível escolher as camadas, ver pendências e clicar em um pad ou trilha para inspecionar. A aba é de leitura. Para editar, volte a **Placa e progresso** e use **Controle manual**.

## Conectar o OpenCode que já está aberto

1. No PowerShell, abra o OpenCode na pasta em que pretende trabalhar. Se já estiver aberto, pode mantê-lo.
2. Com uma placa EasyEDA e um checkpoint validado no Astra, clique em **Conectar ao OpenCode** na aba **IA ao vivo**. A barra de ferramentas da aba da placa também tem o botão **OpenCode…**.
3. Confira a pasta de trabalho selecionada. A lista mostra pastas carregadas pelo serviço local e pode incluir pastas antigas. O acesso é compartilhado entre conversas da pasta. Para limitar o acesso, use uma pasta exclusiva do projeto.
4. Clique em **Conectar** ou **Reconectar**. O Astra valida, cria uma cópia e aguarda o OpenCode confirmar a leitura. A operação pode levar alguns minutos em placas grandes.
5. Na conversa do OpenCode dessa pasta, experimente o pedido abaixo.

> Use o Astra 41. Consulte a ferramenta estado da placa já aberta. Informe as ligações válidas, pendências e vias. Apenas consulte, sem fazer alterações.

O seletor superior alterna entre a placa local e as sessões. Propostas ficam separadas da placa local. **Ver base** permite comparar o desenho e **Localizar alteração** enquadra as mudanças. Em amarelo aparece o traçado proposto e em rosa tracejado, o trecho anterior. Ao terminar a sessão, a última imagem já recebida continua na aba enquanto a janela estiver aberta.

## Atualizar, salvar e desconectar

- **Gerenciar OpenCode → Atualizar placa** valida e envia uma nova cópia do checkpoint local à pasta selecionada. Uma edição manual local não atualiza automaticamente a cópia da IA.
- **Ver sessão** acompanha uma conexão existente sem trocar a placa. **Só criar cópia** publica no catálogo local sem vincular o OpenCode.
- Encerre buscas e salve ou descarte propostas antes de trocar a placa ou desconectar. Para guardar uma edição da IA, peça para usar a ferramenta salvar_copia com a revisão atual e a proposta. O programa grava uma nova pasta em **Resultados MCP**. Abra a cópia editável no Astra para utilizá-la.
- **Gerenciar OpenCode → Desconectar** encerra o vínculo desta versão nessa pasta. Fechar a janela do Astra pode deixar a sessão do OpenCode em funcionamento. Quando o serviço reiniciar, use **Atualizar lista** e **Reconectar** se necessário.

## Privacidade e compatibilidade

A integração usa o CLI local e MCP por entrada e saída padrão. Foi testada com o OpenCode 2.4.2 para Windows. O botão usa uma API experimental do serviço local. Não exige ativar uma porta HTTP do Astra nem editar a configuração global do OpenCode. A instalação precisa manter sua pasta .venv e as dependências locais.

O vínculo libera para as conversas da pasta as ferramentas e o catálogo MCP desta instalação, inclusive outras cópias disponíveis no catálogo. O botão não envia um pedido de IA. Quando você pede uma análise, o OpenCode pode transmitir os dados consultados ao modelo configurado. Desconecte quando terminar.

O DRC mostrado no painel é o interno do Astra. Confira o preenchimento dos planos e rode o DRC final no EasyEDA antes de usar a placa para fabricação.

[Comandos e matemática do roteador](../GUIA_IA_ASTRA30.md)
