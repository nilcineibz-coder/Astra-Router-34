# Astra Router · Modelo 41

**Manual de operação** · Português (Brasil) · [English](manual-en.md) · [Instalação no Windows](../README.md)

O Astra procura caminhos entre terminais, desenha trilhas e vias e verifica o cobre gerado. Você pode parar a busca, retomar um resultado validado e, em projetos EasyEDA Pro, fazer ajustes manuais.

**Trabalhe em uma cópia do projeto.** Antes de fabricar, abra o resultado no editor de origem, refaça o preenchimento dos planos e execute a verificação completa das regras elétricas e geométricas (DRC). Uma placa pode passar no DRC interno do Astra e ainda ter ligações pendentes.

## 1. Primeiro roteamento em cinco passos

Para acompanhar o exemplo, use uma cópia da pasta `boards/pic-programmer`. Antes de começar, a demonstração mostra 86 ligações abertas em duas camadas. O aviso sobre GND indica que o preenchimento dessa rede será conferido no KiCad.

1. Com o Astra [instalado](../README.md), abra o aplicativo. Para executar pelo código-fonte, use `.\.venv\Scripts\python.exe main.py` na raiz do projeto.
2. Clique em **Abrir placa…** (`Ctrl+O`) e escolha [pic-programmer.dsn](../boards/pic-programmer/pic-programmer.dsn). Mantenha os arquivos KiCad da demonstração na mesma pasta. Confira as camadas e as mensagens de importação.
3. Em **Configuração do roteamento → Metas e fases**, escolha **Busca e otimização separadas** e o modo **Equilíbrio**. Para uma demonstração curta, experimente 5 minutos de busca, meta de 100%, 1 minuto de otimização e um trabalhador. São limites sugeridos para o exemplo.
4. Confira **Regras** e **DFM**, clique em **Salvar configuração do projeto** e volte a **Placa e progresso**. Clique em **Rotear** (`Ctrl+R`).
5. Aguarde a validação final e confira as ligações válidas e pendentes. Clique em **Export SES…** (`Ctrl+E`) e importe a sessão na cópia da placa correspondente no KiCad.

![Aba Placa e progresso com a demonstração pic-programmer](images/board.png)

## 2. Escolher o arquivo de entrada

| Origem | Como abrir | O que conferir |
|---|---|---|
| EasyEDA Pro | Selecione um projeto `.eprj2` ou `.epro2`. Se houver várias placas, selecione a desejada e clique em **Usar placa no roteador**. | Confira a placa selecionada, o cobre preservado e os avisos sobre planos e restrições. Para refazer cobre importado, remova os trechos na **cópia** no editor de origem antes da importação. |
| KiCad ou outro editor Specctra | Exporte um arquivo `.dsn` no editor e abra-o no Astra. No KiCad, mantenha o `.kicad_pcb` e o `.kicad_pro` de mesmo nome ao lado do DSN. | Confira as regras detectadas e preencha valores ausentes. Nesta versão, o retorno ao KiCad é feito por sessão `.ses`. |

Na aba **Placa e progresso**, use a roda do mouse para ampliar, arraste com o botão direito para deslocar e pressione `Ctrl+0` para enquadrar a placa. Clique em um pad, componente ou trilha para inspecioná-lo. As caixas das camadas, **Outlines** e **Names** controlam a exibição. Ocultar uma camada mantém suas permissões de roteamento.

## 3. Configurar a busca e o acabamento

Abra **Configuração do roteamento** (`Ctrl+,`). Escolha o **Modo de roteamento** antes dos ajustes individuais, pois a troca de perfil pode alterar várias opções. **Máxima completude** combina estratégias para tentar fechar mais ligações. **Menor comprimento de cobre** prioriza trajetos curtos. Compare resultados com a mesma placa e os mesmos limites.

![Metas e fases na configuração do roteamento](images/settings.png)

A captura mostra 30 minutos de busca. Para seguir o exemplo curto, altere esse campo para 5 minutos e salve a configuração.

### Tempo e processamento

Em **Metas e fases**, escolha **Busca e otimização separadas** para usar os controles abaixo.

| Controle | Efeito |
|---|---|
| **Tempo máximo de busca (minutos)** | Divide o prazo entre negociação, recuperação local e demais tentativas de novas ligações. Zero desativa a meta de tempo. |
| **Meta de conexões válidas (%)** | Ao atingir a porcentagem, a busca pode avançar para o acabamento. Zero desativa a meta percentual. Mantenha pelo menos uma meta ativa. |
| **Tempo máximo de otimização (minutos)** | Reserva um período separado para melhorar as conexões existentes. Zero pula essa etapa. |
| **Processamento** | Escolha de uma a seis variantes simultâneas. Comece com uma se a memória for limitada. O Astra pode reduzir o número de trabalhadores durante a execução. |

A primeira meta de busca atingida encerra a fase. O motor também pode terminar antes se esgotar as alternativas. A otimização pode parar por falta de melhorias. A conferência final leva tempo adicional. Por exemplo, 60 minutos de busca e 20 de otimização são dois limites separados, sem garantia de duração exata de 80 minutos.

### Regras, camadas e qualidade

- **Regras e DFM.** Confira largura, folgas, borda, diâmetro e furação das vias. Compare o perfil de fabricação com os requisitos da placa. Escolha **Manter regras originais** quando precisar preservar as regras importadas.
- **Camadas e redes.** Marque **Mostrar ajustes avançados**. Para reservar uma camada para terra, selecione **Somente redes escolhidas** e a rede de terra pelo nome exato. Essa política restringe novas trilhas. O plano de cobre precisa existir no projeto, e a continuidade deve ser conferida após o preenchimento.
- **Fanout inteligente.** Ajuda a criar saídas dos pads em regiões densas. Se as vias disputarem espaço, examine as saídas e os limites de via antes de alterar as regras.
- **Roteamento.** Em EasyEDA, **Comp-Star V2** agrupa ligações por distância. A **Reconexão dinâmica das redes** permite procurar outros terminais da mesma rede. A recuperação local tenta liberar passagens bloqueadas.
- **Campo de repulsão.** Ajuste o peso e o alcance para orientar trilhas de passagem para corredores livres. Peso zero desliga a repulsão e a preferência de paralelismo. Com **Mostrar campo na placa**, escolha a camada na vista da placa.
- **Custos e vias.** Um custo de comprimento maior que 1 desestimula uma camada. Reduzir o custo da via favorece mudanças de camada. O limite de zero vias por ligação impede novas vias. Um custo alto ainda permite passagem onde as regras autorizam.
- **Acabamento final.** No EasyEDA, ative **Acabamento** e **Humanizar o traçado final**. Para ajustar curvas, paralelismo ou alinhamento de vias, consulte **Acabamento avançado**.

Clique em **Salvar configuração do projeto**. O arquivo `.weaveengine.json` fica ao lado da entrada e pode incluir um identificador da placa. As configurações ficam bloqueadas durante a execução.

### Modo completude

A distribuição 41.1.0 está em inglês. Consulte o [manual em inglês](manual-en.md) para os nomes atuais dos controles. Este guia conserva os nomes em português da versão anterior.

A recuperação também aceita projetos DSN compatíveis. Ela confere o arquivo de origem e suas regras, exclui redes declaradas como planos e mantém o afinamento local desativado. Use **Export SES…** e confira a sessão no editor original após preencher os planos. O controle manual de trilhas continua exclusivo dos projetos nativos EasyEDA Pro.

Em **Configuração do roteamento → Metas e fases → Modo completude**, escolha como o Astra deve reagir quando o número de ligações validadas parar de crescer.

- **Mediante solicitação** é o padrão. O Astra pergunta antes de trocar de modo. A busca continua enquanto houver estratégias. Se entrar uma ligação nova, a solicitação antiga perde a validade. Recusar ou fechar o aviso dispensa novas perguntas nessa execução. Se as estratégias se esgotarem e o intervalo de estagnação já tiver passado, o Astra aguarda a resposta por até 60 segundos, dentro do tempo restante da busca.
- **Automático** inicia a recuperação assim que a estagnação for detectada, sem exigir confirmação.
- **Tempo sem novas ligações** define quantos minutos o Astra aguarda desde o primeiro checkpoint elegível ou o último aumento de completude. O padrão é **15 minutos**. Escolha de 1 a 1.440 minutos inteiros e salve a configuração do projeto. Você pode mudar o intervalo antes de retomar um checkpoint.
- **Tempo máximo de recuperação** começa em **30 minutos**. Vale o menor entre esse limite e o tempo restante da busca. Se restarem oito minutos, a recuperação terá até oito minutos. Uma validação em andamento pode terminar depois desse limite. A humanização tem tempo próprio.

Cada nova ligação validada reinicia a contagem. Prévias e ajustes estéticos não a reiniciam. Enquanto a negociação estiver ativa, uma mesma variante também precisa concluir pelo menos seis rodadas desde o último ganho.

Se as estratégias se esgotarem antes, o painel mostra quanto falta para completar o intervalo escolhido. Quando o tempo sem novas ligações iguala ou supera o limite total de busca, o menu avisa que faltará tempo para a recuperação. Se o prazo restante for insuficiente após esgotar as estratégias, o Astra segue para o acabamento. A troca exige pendências, meta ainda não atingida e tempo de busca disponível.

Na busca por fases do EasyEDA, o Astra parte do melhor cobre aceito, concentra o trabalho em uma pendência de cada vez e preserva os contatos já validados. Cada ganho aprovado pelo DRC e pela verificação de conectividade é salvo como revisão local. Antes de conservar a humanização, o Astra confere novamente a conectividade. Se a revisão falhar, ele preserva o último resultado válido.

A troca integrada exige uma sessão local que possa salvar checkpoints. Ela fica fora de estudos em lote, da otimização isolada, do modo que ignora áreas proibidas e da validação externa obrigatória de planos. Para iniciar uma recuperação por conta própria sobre uma revisão compatível, use **Recuperação intensiva** (Ctrl+Alt+R).

## 4. Acompanhar e interpretar o resultado

| Indicação | Interpretação |
|---|---|
| **Prévia** | Mostra o trabalho em andamento de uma variante. Parte das trilhas ainda pode ser removida durante a validação. |
| **Portões acima da capacidade** | São passagens da triangulação em disputa. Uma única trilha pode atravessar vários portões. A contagem não equivale ao número de ligações pendentes. |
| **Checkpoint validado** | É um resultado preservado após as verificações do motor. Use essa contagem para avaliar o progresso. |
| **Validação final** | Aguarde a conclusão antes de registrar o resultado. Confira também os avisos, o número de vias e as redes ainda abertas. |

A completude é a razão entre ligações válidas e ligações consideradas na execução. Para comparar resultados, confira se o total e o tratamento dos planos são os mesmos. O editor de origem pode contar objetos desconectados de outra maneira.

Para investigar uma execução, abra `WeaveEngine_execucoes` na pasta da placa. Cada execução tem sua própria pasta. **eventos.jsonl** registra configurações, etapas e erros. **rodadas.csv** ajuda a comparar congestionamento, variantes e progresso ao longo do tempo.

## 5. Parar, retomar ou reorganizar

| Objetivo | Ação |
|---|---|
| Interromper com segurança | Clique em **Parar** (`Ctrl+.`). No modo por fases, aguarde a preservação do resultado e a liberação dos comandos. Se ainda não houver resultado validado, pode não existir uma retomada disponível. |
| Continuar depois | Reabra o mesmo arquivo no mesmo local. Confira o checkpoint recuperado e clique em **Retomar** (`Ctrl+R`). Se o Astra oferecer as regras da execução anterior, aceite para retomar com elas. A reconstrução pode demorar e o acabamento pode ser refeito. |
| Começar novamente | Salve uma cópia do resultado antes de usar **Iniciar do zero** (`Ctrl+Shift+R`). A busca usa a placa de origem e deixa de lado as edições manuais daquela sessão. |
| Melhorar só o desenho | Com um checkpoint EasyEDA compatível, use **Otimizar roteamento existente** (`Ctrl+Alt+O`). É preciso usar o modo por fases, a validação interna dos planos, acabamento e humanização ativos e tempo de otimização positivo. |

No Windows, os checkpoints automáticos ficam em `%LOCALAPPDATA%\WeaveEngine\checkpoints`. Mudar a origem ou as regras pode impedir a retomada. O arquivo de configuração e o checkpoint têm funções distintas. Para compartilhar o resultado, exporte a placa ou a sessão.

## 6. Ajustar no Astra as trilhas de um projeto EasyEDA Pro

Abra **Controle manual** (`Ctrl+M`). Durante uma busca por fases, **Pausar e editar** pede a parada e aguarda um checkpoint validado. O editor trabalha sobre um rascunho.

| Operação | Como executar |
|---|---|
| Traçar | Pressione `T` e clique em um pad pendente, indicado por um círculo verde quando as guias estão visíveis. Clique para fixar cada trecho. Use `B` para inverter a dobra e `Esc` para encerrar mantendo os trechos já fixados. |
| Trocar de camada | Durante o traçado, pressione `V` ou clique com o botão direito. Escolha a camada de destino para propor uma via. |
| Selecionar e mover | Pressione `M` e arraste um trecho. Arraste no vazio para selecionar os trechos inteiramente dentro do retângulo. Use `Ctrl` + clique para somar ou retirar itens. Se houver sobreposição, confira a camada ativa. |
| Ajustar pontos | Dê duplo clique para criar um ponto. Arraste os pontos brancos. Use `Ctrl` + clique para fixar ou liberar um ponto. Os vermelhos estão fixos e os azuis protegidos. `L` trava ou libera a trilha inteira. |
| Organizar | Experimente **45° / 90°**, **Livre** ou **Inteligente**. O limite de **Empurrão** inclui a própria trilha e vai até cinco. `R` reconstrói o trecho entre pontos fixos. |
| Excluir ou desfazer | `Delete` retira o trecho editável selecionado ou simplifica um ponto selecionado. Uma remoção que interrompe a conexão pode reabrir uma pendência. Use `Ctrl+Z` para desfazer e `Ctrl+Y` para refazer. |

Use **Verificar DRC** e confira a conectividade. **Aplicar** valida e incorpora as mudanças. **Cancelar** descarta o rascunho. A edição aplicada é guardada separadamente e tem prioridade na reabertura. Salve também uma cópia do projeto.

Para buscar as pendências depois de editar, escolha **Continuar automático**. O Astra cria uma nova cópia com **todo o cobre atual fixo** e reconstrói o mapa. Se precisar mover essas trilhas de novo, volte à placa anterior.

## 7. Salvar e verificar no editor de origem

- **EasyEDA Pro** — Use **Salvar resultado EasyEDA…** (`Ctrl+E`) e escolha um novo nome. O Astra sugere `.parcial` ou `.roteada` antes da extensão. Abra a cópia no EasyEDA Pro.
- **Specctra DSN** — Use **Export SES…** (`Ctrl+E`) e importe o `.ses` na placa que deu origem ao DSN. Em uma placa parcial, o nome sugerido termina em `.parcial.ses`.
- **Imagem** — Use **Export SVG…** para inspeção visual ou documentação. O SVG não contém uma sessão editável do roteador.

No editor de origem, refaça os planos e rode o DRC completo. Confira pendências, folgas, vias, continuidade dos planos, separação de componentes e eventuais requisitos de comprimento e pares diferenciais. Corrija e valide novamente antes de fabricar.

## 8. IA ao vivo e doações

**IA ao vivo** permite inspecionar o último checkpoint local ou acompanhar uma sessão de IA. Para conectar o OpenCode, abra uma placa EasyEDA com checkpoint validado e use **Conectar ao OpenCode**. Escolha uma pasta de trabalho dedicada. O assistente trabalha numa cópia e as informações consultadas podem ser enviadas ao provedor configurado. Consulte [IA ao vivo](IA-AO-VIVO.md) e o [guia de comandos](../GUIA_IA_ASTRA30.md).

**Doações** oferece apoio voluntário. **Copiar chave Pix** copia a chave para a área de transferência. A escolha do valor e a confirmação do destinatário ficam no aplicativo do banco. O uso do Astra é gratuito.

## 9. Solução de problemas

| Sintoma | O que verificar |
|---|---|
| **Rotear** não inicia | Volte a **Placa e progresso**, confirme a placa aberta e corrija eventuais avisos na configuração. Se aparecer um alerta sobre o núcleo compilado, revise a [instalação](../README.md). |
| A prévia muda e o checkpoint permanece igual | Consulte as últimas rodadas e os descartes no registro. Procure conflitos recorrentes, saídas de pads ou restrições de camada. Compare uma alteração por vez. |
| **Retomar** ou **Otimizar** não aparece disponível | Confira origem, regras e tipo de checkpoint. Edições manuais usam **Continuar automático**. A otimização independente exige um resultado EasyEDA retomável. |
| Falta memória | Após parar e preservar o resultado, reduza **Processamento** e confira o espaço disponível no disco antes de retomar. |
| O CAD aponta erros adicionais | Verifique se abriu a cópia correta e refez os planos. Compare regras e unidades com as da entrada. Resolva os erros no editor antes de produzir a placa. |

As capturas mostram a placa [pic-programmer dos desenvolvedores do KiCad](../boards/README.md), adaptada para demonstração e distribuída sob [CC BY-SA 4.0](../boards/LICENSES/CC-BY-SA-4.0.txt).
