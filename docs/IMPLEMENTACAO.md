# Implementação aprovada — WeaveEngine

Base: tag v1.0.2, commit 6a8b4dc40c3399dce4ae5e28437bd931cdfcf32a.
O ZIP original não é alterado. Esta é uma derivação experimental, sem vínculo
com a JLCPCB e sem alegação de certificação DFM.

## Estado atual e executáveis

**Prévia 06 — correção da admissão de memória:** a estimativa de construção
considera os pads e obstáculos presentes em cada camada. O pico de uma tarefa
usa a maior camada, enquanto os mapas retidos usam a soma das estimativas
individuais. Pads que atravessam várias camadas continuam contados em cada uma.
A prévia 05 usava toda a geometria em cada tarefa e repetia a maior reserva;
isso podia recusar placas antes de iniciar qualquer trabalhador. O log agora
informa também o mínimo estimado. As verificações anteriores às alocações permanecem ativas.

Por solicitação do usuário, a prévia 06 também permite até seis trabalhadores,
limitados pelos núcleos disponíveis. O automático reserva um núcleo; no modo
por fases, a validação é reservada a partir da capacidade da máquina, sem
subtrair novamente um trabalhador de um limite manual menor. O orçamento
automático usa o menor entre 40% da RAM física e 60% da RAM disponível, sem
o teto fixo anterior de 6 GiB. O usuário pode definir um valor manual em MiB
na seção Modo, CPU e memória. Configurações originais do usuário não foram alteradas.
A seleção final de regressões teve 89 aprovações e três casos POSIX ignorados
(`machine-resources-final.xml`), incluindo limites de CPU para máquinas de
1, 2, 4, 8 e 32 núcleos, memória automática acima de 6 GiB e preservação
do histórico de recursos quando o checkpoint vem de um trabalhador.

No DSN informado pelo usuário, a admissão de construção com orçamento de
5.709 MiB passou de aproximadamente 11.600 MiB para 4.600 MiB estimados. Isso é
uma correção da estimativa, não uma medição de pico nem garantia de roteamento
completo. Os 25 testes de recursos passaram em 5,81 s; as regressões de
paralelismo, fases e busca limitada também passaram (três casos POSIX ignorados).
Uma fixture inicial pequena ficou abaixo do piso de estimativa para todas as
camadas; foi corrigida para exercitar densidades diferentes, sem alterar o runtime.

As prévias 01 e 02 preservam as entregas anteriores. A **prévia 03** acrescenta
busca/otimização com metas, validação da conectividade exportada, cancelamento
com resultado preservado e redução de memória do heap. O executável Windows
foi testado para abrir, rotear, retornar a interface ao estado disponível,
exportar e reler o SES. Seus 52 módulos do projeto correspondem às fontes.
A consolidação da suíte completa e dos retestes das correções finais registra
**332 casos aprovados, 3 ignorados no Windows e nenhuma falha pendente**.
As falhas iniciais e seus retestes permanecem nas evidências do pacote.
A **prévia 04** acrescenta políticas de camadas, regiões de cobre, exportação
KiCad com preenchimento/DRC, correspondência geométrica DSN/PCB e reconstrução
de caminhos longos. A suíte geral teve 461 aprovações e 3 casos ignorados; os
21 testes nativos adicionais passaram: **482 aprovações, 3 ignorados, nenhuma
falha pendente**. O teste do executável pela interface terminou em 39,97 s com
exportação SES e KiCad aceita, originais intactos e 55 módulos correspondentes
às fontes, além do helper externo conferido. A placa sintética teve zero erros
e zero conexões abertas no DRC, com quatro avisos registrados (via fixa ligada
em uma só camada e três referências sobre máscara). Isso não é aprovação de
fabricação nem benchmark de velocidade do roteador.

As fontes posteriores à prévia 04 incluem capacidade dinâmica de passagens,
MST esparsa exata, admissão estimada de CPU/RAM e código de provas nativas.
Essas alterações não estão no ZIP da prévia 04. Após a etapa de melhorias sem
empacotamento, o usuário autorizou a **prévia 05 para testes locais**, em
06/12/2026. O pacote contém executável Windows, fontes GPL, licenças, evidências
e identificação das fontes usadas no build.

**A prévia 05 distribui o roteador atualizado. O motor Cypress, a aba de
posicionamento e a edição manual de componentes ainda não estão implementados.**
Esses recursos estão em discussão. A geração de ZIP não altera esse escopo.

**Escopo reduzido pelo usuário em 06/12/2026:** as integrações nativas KiCad e
EasyEDA ficam adiadas. A prévia 05 usa **DSN → roteamento → SES**,
com DFM local, políticas de camadas e controle de busca/otimização/CPU/memória.
No fluxo da interface/sessão, `features.NATIVE_INTEGRATIONS_ENABLED=False`
impede o preenchimento, as provas nativas e a exportação direta, mesmo com configurações antigas
ativadas. O código e seus testes ficam preservados para retomada futura; as
seções nativas abaixo registram trabalho desenvolvido, não recursos ativos.
A leitura local de informações adicionais junto ao DSN continua disponível;
ela não executa o CAD nem comprova conectividade de planos preenchidos.
APIs internas e o helper nativo permanecem disponíveis para desenvolvimento
quando chamados diretamente por scripts. A CLI tradicional continua com seu
fluxo próprio; os novos controles de DFM e fases estão na interface/sessão.

As fontes atuais superam o limite lógico de 15 fios por porta e admitem o
crescimento dos buffers de busca conforme o orçamento. Novos
adaptadores CAD, ampliação do perfil para processos de fabricação adicionais
e um teto absoluto de RSS do processo pertencem a evoluções futuras. Este
documento não declara certificação de fabricação nem equivalência completa
com um roteador comercial.

## SES e posicionamento no EasyEDA Pro — verificação da prévia 05

Em 06/12/2026 foi inspecionado o código oficial instalado do **EasyEDA Pro
3.2.209.8a704eab**, módulo PCB **3.2.195.6b67774e** e API **0.3.59.1ca9efb5**.
Nessa versão, os caminhos de importação SES pelo menu e pela API **ignoram a
seção `placement`**: leem redes, trilhas e vias e não encaminham posições,
rotações ou lado dos componentes ao importador. O formato SES comporta
posicionamento, mas esse importador não o aplica.

O parser real e os dois adaptadores foram executados isoladamente em Node,
com os serviços de CAD/interface substituídos por mocks. Quatro controles
passaram: SES de referência, SES com componente deslocado/girado/trocado de
lado, SES sem `placement` e SES com somente `placement` e rotas vazias. Os
três primeiros produziram os mesmos dados de trilhas/vias; o último não
produziu objetos para importar. Nenhum projeto do usuário foi aberto ou
modificado. Isso confirma o descarte de `placement` nesse build; não é teste
de ponta a ponta da aplicação nem certificação de conversões geométricas.
Outras versões e atualizações remotas dos módulos precisam de nova verificação.

A evidência contém versões, hashes SHA256, funções/offsets inspecionados e
resultados em `validacao/easyeda-ses-verification/verification.json` no pacote.
O verificador lê a instalação local; o código proprietário do aplicativo não
é redistribuído. Os quatro SES sintéticos acompanham a evidência para reproduzir
o teste isolado e não correspondem a uma placa de produção.

**Consequência para a integração futura:** além do SES de roteamento, será
necessário um mecanismo para sincronizar o posicionamento no EasyEDA Pro,
como uma extensão/API ou atualização nativa a ser definida. A prévia 05 mantém
os componentes nas posições importadas; portanto o usuário pode testar o
fluxo DSN → roteamento → SES com a placa de origem no mesmo posicionamento.
A aba Cypress e o movimento manual continuam fora desta prévia.

Fontes oficiais de contexto (a omissão de posicionamento na documentação,
isoladamente, não comprova sua ausência no importador):

- https://prodocs.easyeda.com/en/pcb/route-auto-routing/
- https://prodocs.easyeda.com/en/api/reference/pro-api.pcb_document.importautoroutesesfile.html

## Correção SES na preparação da prévia 05

O exportador passou a proteger nomes de camada com espaços, aspas, barras
invertidas ou parênteses nas trilhas, teardrops e padstacks de vias. Nomes
simples, como `TopLayer` e `BottomLayer`, mantêm a escrita anterior. Foram
aprovados oito novos casos de releitura e 12 regressões de conectividade:
**20 aprovações em 1,64 s**, em `work/ses-layer-names-final.xml`.

## Prévia 04: camadas e planos nativos

- A seção **Camadas e redes** permite camadas livres, preferenciais para redes
  escolhidas, exclusivas, proibidas para redes escolhidas e bloqueadas para novas
  trilhas. Os nomes são os nomes exatos importados, sem separar redes por vírgula.
- Preferência reduz apenas o custo de novo comprimento na camada. Não reduz o
  custo já acumulado, o preço das vias, congestionamento ou penalidades. As
  restrições obrigatórias são conferidas na busca, no commit e no SES exportado.
- Pads e vias podem atravessar camadas restritas, sujeitos aos afastamentos.
  Cobre fixo conflitante exige correção no CAD ou alteração explícita da política;
  não é apagado. Cobre fixo em camadas fora da busca continua válido quando não
  existe uma política explícita em conflito.
- Pads em camadas não roteadas permanecem como terminais elétricos. Desabilitar
  uma camada não remove conexões pendentes da contagem de conclusão.
- Trilhas fixas em formatos não suportados e vias fixas sem padstack utilizável
  interrompem a importação com mensagem, em lugar de desaparecer do modelo.
- Preenchimentos nativos são importados com ilhas, furos e indicação de cache
  não verificado. Não são usados como prova de conexão na busca ou otimização.
- A seção **Planos de cobre** configura regiões por camada/rede, placa inteira
  ou retângulo, conexões térmicas/sólidas e prioridade. Retângulos usam coordenadas
  do CAD em mm; o recorte mantém os furos e as ilhas do contorno da placa.
- A ação **Exportar KiCad** usa as configurações da execução, cria uma pasta nova
  com uma cópia nativa, importa o SES, preenche zonas e executa o DRC do KiCad.
  O original deve corresponder ao DSN e permanece intacto. Erros, avisos e
  conexões abertas são reportados separadamente; uma cópia com pendências serve
  para revisão e não é declarada concluída.
- A revisão do PCB, projeto e regras é verificada por hash. Um DSN gerado da
  origem atual é comparado ao modelo roteado, inclusive geometria/camadas dos
  pads e contorno; isso detecta um DSN que já estava desatualizado ao abrir.
- Na cópia JLCPCB, mínimos globais também valem para planos, verificações
  essenciais são habilitadas e afastamentos locais são preservados/elevados.
  Aberturas reais de máscara são comparadas ao preenchimento final. No caso
  medido, o afastamento insuficiente de 0,0505 mm foi recusado; a correção deu
  0,0925 mm para o mínimo de 0,09 mm. Os testes distinguem máscara habilitada
  de uma abertura hipotética e documentam a correção da fixture inicial.
- No executável da prévia 04, novos planos são criados pela exportação explícita.
  Nas fontes posteriores, a integração descrita abaixo permite que participem
  das metas e da validação das propostas. A validação nativa continua distinta
  da classificação parcial DFM; a máscara escolhida consta do relatório, mas
  ainda deve ser definida no stackup/pedido de fabricação.

O preenchimento e DRC usam o KiCad instalado, incluindo seu Python com pcbnew.
Os testes reais estão sendo feitos com KiCad 10.0.7. A distribuição da aplicação
inclui o adaptador, sem redistribuir o KiCad.

## Após a prévia 04: planos dentro da execução — integração adiada

O código da opção **Verificar conexões dos planos durante a execução** foi
integrado ao modo por fases, mas está desativado nesta entrega: o padrão da
configuração é falso e a flag de produto bloqueia até configurações antigas
que a habilitavam. A descrição abaixo registra a implementação preservada
para uma retomada futura. Quando habilitada em desenvolvimento, exige o KiCad e a
placa nativa correspondente ao DSN. Planos existentes e regiões configuradas
podem participar das metas somente após importar o SES em uma cópia, preencher
as zonas, executar o DRC e obter a conectividade nativa. O cache de preenchimento
importado e o contorno de uma zona continuam sem valor de prova elétrica.

- Uma prova inicial pode atingir a meta antes de iniciar o processo de busca.
  Uma prova parcial mantém a busca ativa; conexões novas são contadas somente
  depois de sua validação nativa. Terminais isolados permanecem no denominador.
- O refill/DRC consome o prazo absoluto da fase corrente. Uma prova concluída
  tarde não pode ser admitida. Desabilitar a opção não autoriza contar planos
  sem prova nas metas.
- `NativeProof` vincula geometria, SES, origem PCB/PRO/DRU, configurações,
  regiões e ferramentas ao artefato verificado. O cache só reutiliza a mesma
  identidade de conteúdo; alterações de trilhas/vias exigem outra prova.
- Na otimização, ficam congelados a partição completa dos terminais e o hash
  do contexto nativo. Preservar apenas a contagem de conexões não basta;
  mudar origem, regiões ou configurações também impede aceitar a proposta.
  Permanecem as restrições sobre vias e geometria fixa já descritas abaixo.
- Com prova nativa, a otimização também propõe remover uma polilinha gerada
  inteira por vez, priorizando maior comprimento e usando o ID como desempate.
  Essas propostas vêm depois da remoção de vias e antes dos atalhos de vértices.
  Cobre fixo permanece intacto, assim como os registros de conexões pendentes.
  A proposta invalida prova e reforços antigos e exige novo refill/DRC dentro
  do prazo. Remover cobre pode liberar um plano e criar uma conexão nova:
  qualquer perda ou união de grupos congelados faz a proposta ser recusada.
- O resultado completo exige uma prova nativa completa quando essa validação
  é necessária. Zonas novas vazias e outras pendências do KiCad não desaparecem
  porque todos os terminais do modelo estão no mesmo grupo. Uma prova completa
  nunca pode regredir para incompleta durante a otimização, inclusive quando
  a conclusão foi alcançada numa aceitação intermediária.
- A publicação de um checkpoint nativo copia exatamente os bytes já validados,
  com verificação dos hashes, sem novo import/refill. As configurações salvas
  da execução acompanham o resultado; não se troca silenciosamente a prova por
  outra exportação depois de encerrar a fase.
- Se a execução exigia prova nativa e terminou sem um checkpoint aprovado,
  a GUI bloqueia a exportação nativa antes de iniciar qualquer processo. Não
  faz um refill novo fora do orçamento como substituição silenciosa da prova.
  O usuário pode revisar os limites/configuração e rotear novamente. O fallback
  de exportação independente permanece para execuções que não exigiam prova.

A integração registra **20 testes aprovados**, incluindo dois testes com KiCad
real: plano que atende à meta antes de abrir o trabalhador e plano parcial que
continua até validar o cobre novo. Evidência: `native-session-integration.xml`
na raiz do workspace. Os testes de congelamento e conclusão estão também em
`work/native-freeze-context-final.xml` e `work/native-completion-final.xml`.

A falha operacional de uma prova posterior preserva o último checkpoint
validado. Isso também cobre uma falha ao iniciar a tentativa Razoável quando
há um resultado Bom retido. **Nove contratos passaram em 6,72 s**, sem exigir
KiCad, em `tests/test_native_session_contracts.py`. Essa verificação é posterior
ao conjunto de 20 testes acima; os resultados não são apresentados como uma
nova execução da suíte completa.

As verificações posteriores estão registradas separadamente:

| Escopo | Resultado | Evidência no workspace |
| --- | --- | --- |
| Fases nativas, contratos, busca limitada, congelamento e recursos, antes da remoção de trilhas | 46 aprovados em 62,565 s | `native-phase-resources-final.xml` |
| Contratos e regressões incluindo remoção de trilhas, preservação de partições, prazo e conclusão monotônica | 64 aprovados em 8,443 s | `work/native-wire-removal-contracts.xml` |
| Remoção de trilha com KiCad real | 1 aprovado em 21,879 s | `native-wire-removal-real.xml` |

No teste real, a otimização removeu toda a trilha GND gerada somente após uma
nova prova de preenchimento, mantendo as partições, o contexto nativo e a placa
original intactos. Os conjuntos acima têm sobreposição e **não devem ser
somados como casos únicos**, nem apresentados como nova suíte completa ou
novo pacote distribuído.

## Primeira entrega: base corrigida e nova aba

- Nova aba principal **Configuração do roteamento**, reaproveitando o editor
  de parâmetros reais do motor. A janela da placa continua disponível.
- Modos Velocidade, Equilíbrio e Qualidade alteram somente o esforço de busca.
  Valores individuais permanecem editáveis. Abrir uma configuração salva não
  reaplica o preset por cima dos ajustes manuais.
- Configuração por projeto em `<placa>.weaveengine.json`, ao lado do DSN.
  Projetos sem esse arquivo herdam os padrões globais. O salvamento é atômico.
- Validar configuração e restaurar padrões. Os campos ficam bloqueados durante
  a execução. Alterações invalidam a retomada do estado anterior.
- CPU automática reserva um núcleo e usa até três trabalhadores; o valor manual
  é limitado aos processadores lógicos detectados. Disputas entre variantes e
  buscas por camada respeitam esse número. Isso não é afinidade de CPU nem um
  teto de utilização total das bibliotecas externas.
- Carregamento estrito de tipos: textos não viram booleanos. Valores não finitos,
  negativos e parâmetros incompatíveis não entram silenciosamente no motor.
- Correções de resultado completo, inserção topológica rejeitada, nomes em XML
  e SES e recusa de entradas DSN truncadas ou com raízes extras.
- Verificação independente detecta cobre fora do contorno e colisões de vias;
  lê o diâmetro exportado. Padstacks sem círculo são sinalizados como não
  verificados. Não é ainda uma auditoria elétrica/DFM completa.
- Histórico de tempos também passa a usar substituição atômica.

## Integração atual: duas fases e limites

O controle de `weaveengine/execution.py` está ligado ao motor, à sessão e à
GUI. A seção **Metas e fases**, dentro da aba de configuração, expõe:

| Campo salvo | Unidade e padrão | Valor zero |
| --- | --- | --- |
| `execution_mode` | `phased` por padrão; `legacy` opcional | Não se aplica |
| `search_time_limit` | Minutos; padrão 30 | Desliga a meta de tempo |
| `connection_target` | Porcentagem; padrão 100 | Desliga a meta de conexões |
| `optimization_time_limit` | Minutos; padrão 1 | Desliga a otimização |

Pelo menos uma meta de busca deve estar habilitada. A busca termina quando
atinge **tempo OU percentual**, o que ocorrer primeiro. O relógio monotônico
mede tempo transcorrido, não tempo acumulado de CPU. Tentativas Bom/Razoável e
variantes paralelas compartilham o orçamento; iniciar outra tentativa não
reinicia o prazo. Resultados cuja validação termina depois do limite não são
admitidos como novos checkpoints.

A otimização tem orçamento independente, contado desde a transição da busca.
Esse tempo inclui a limpeza/encerramento cooperativo dos trabalhadores antes
de otimizar; não é acrescido novamente após essa espera. Estagnação pode
encerrar a otimização antes do limite. O orçamento controla a admissão de
resultados: uma chamada indivisível de geometria ou do kernel pode retornar
depois do prazo, mas seu resultado tardio é descartado. Isso não equivale a
interromper uma instrução da CPU exatamente no instante configurado.

Ao entrar na otimização, ficam congelados os grupos exatos de terminais
conectados pelo cobre, as regras, as camadas e a geometria fixa. São permitidos
encurtamentos e deslocamento/remoção de vias existentes que preservem esses
grupos. Quando há prova nativa, também se permite remover trilhas geradas
redundantes, mediante nova prova com os mesmos invariantes. Não se aceitam
novas conexões, perda/troca de conexões, novos
identificadores de via ou mudança da rede/dimensão de uma via. Igualdade na
quantidade de conexões ou vias, isoladamente, não satisfaz essa condição.
Reforços das junções são regenerados para a proposta alterada antes de sua
aceitação, para não exportar reforços da geometria anterior.

Fanout pertence à busca, antes de congelar as conexões e vias. Contornos de
planos sem preenchimento e sites de vias abandonados não comprovam
continuidade. Pads inacessíveis não desaparecem da contagem de pendências.
O botão Parar solicita cancelamento cooperativo e preserva o último checkpoint
validado disponível. A GUI mostra Busca, Otimização e Validação final
separadamente; o tempo restante de uma fase é um limite, não uma previsão de
quando toda a execução terminará. A validação final fica fora dos dois
orçamentos e mantém seu estado visível.

O modo legado conserva `time_limit`, em minutos, com a semântica antiga de
limitar refinamentos. Esse campo fica desativado na GUI quando `phased` está
selecionado. Um JSON antigo com `time_limit` positivo migra esse valor para o
limite de busca somente quando não possui `execution_mode` nem
`search_time_limit`; escolhas já salvas nos campos novos são preservadas.

Os testes específicos cobrem transição por uma das metas, metas desativadas,
resultados atrasados, invariantes de conectividade e vias e eventos da GUI.
A verificação independente também compara os grupos de terminais do SES
efetivamente exportado, incluindo coordenadas arredondadas, largura das trilhas,
reforços emitidos como trilhas e cobre das vias em cada camada. Desenhos e
aberturas de máscara não contam como conexões. Uma divergência impede aceitar
o checkpoint e a exportação preserva o SES anterior. A validação conjunta e
o teste do executável da prévia 03 estão registrados nas evidências da entrega.

No Windows, a fila entre variantes pertence a um processo coordenador próprio;
encerrar uma variante durante uma mensagem grande não deixa um quadro parcial
na fila do receptor. O número de mensagens em espera é limitado e o progresso
visual pode ser descartado para dar prioridade aos checkpoints. Suavização e
reforços habilitados são construídos durante a busca, antes do fanout e da
admissão do checkpoint, inclusive quando a otimização estiver desativada.

## Segunda entrega: DFM com relaxamento controlado

- Nova seção DFM na aba de configuração, com sete cores de máscara (verde por
  padrão), cobre de 1 ou 2 oz, fresagem/corte em V e **Exigir no mínimo Bom**.
- Novos projetos usam o perfil JLCPCB recomendado. A interface apresenta as
  diferenças e permite manter as regras originais. Configurações antigas,
  sem o campo de perfil, migram preservando as regras originais.
- **Bom** é o alvo conservador definido pelo projeto; **Razoável** corresponde
  aos limites publicados implementados; **Ruim** indica violação. Os alvos
  numéricos de Bom não são apresentados como a tabela oficial do JLCDFM.
- O motor sempre inicia com Bom. Com a exigência desligada, pode fazer uma
  segunda tentativa a partir do DSN original, usando os mínimos publicados.
  Não repete se terminou todas as conexões, se está retomando um resultado ou
  se a fase de busca já terminou. No modo legado, continua respeitando o
  limite de tempo herdado. Mantém Bom se não houver ganho aceitável. Uma nova
  tentativa não reutiliza mapas de regras diferentes nem renova o orçamento
  compartilhado de busca no modo de duas fases.
- Classes explícitas conservam a largura exata. Seus afastamentos e os mínimos
  do projeto KiCad permanecem obrigatórios, inclusive sem `.kicad_pcb` ao lado.
  O estreitamento de uma rede inteira não pode apagar essas classes. Regras
  tipadas DSN são preservadas de forma conservadora no afastamento global.
- O padstack SES acompanha o tamanho efetivamente usado para a via, também
  quando alterado manualmente. Corrigida a divergência entre motor e exportação.
- A classificação separa regras configuradas, medidas do SES e máscara nativa
  importada. Verifica cobre SMD de redes distintas, pontes de máscara importadas,
  abertura até trilha de outra rede e furos de vias (mesmo sendo da mesma rede).
  Índices espaciais limitam a busca aos vizinhos relevantes.
- Removida uma construção redundante do mapa topológico na GUI e no CLI com
  ajustes de custo. Os custos são derivados do mapa que o motor já construiu.
  Isso evita esse trabalho e sua memória temporária; não é ainda um benchmark
  de ganho percentual de velocidade.
- No perfil JLCPCB, a exportação mede um SES temporário antes de substituir o
  anterior. Ruim é recusado; Razoável é recusado enquanto Bom for obrigatório.
  O relatório `.ses.dfm.json` inclui fontes, revisão, alterações de regras,
  classificação parcial, pendências, conectividade e SHA-256 do SES. Tentativas
  rejeitadas geram `.ses.rejected.dfm.json`, preservando o SES anterior.
- A cor é armazenada na configuração e no relatório; SES não transporta cor
  de máscara. Confirmá-la no CAD/pedido de fabricação continua necessário.

### Cobertura e limites desta etapa

Perfil local parcial para FR4 convencional. Não é aprovação do JLCDFM nem
certificação da placa. A espessura/empilhamento, materiais especiais, HDI,
impedância, serigrafia e todos os furos/polígonos finais ainda precisam de
verificação nativa/Gerber. A cor não altera arbitrariamente as regras do cobre.
Sem dados nativos de máscara, a cobertura fica explicitamente pendente.
Conflitos de footprints fixos são reportados, sem modificar pads silenciosamente.
O CLI legado ainda usa as regras originais; o fluxo DFM está integrado à GUI e
à API `session.route_design`. O controle de duas fases foi validado e distribuído
na prévia 03; camadas e exportação nativa foram distribuídas na prévia 04. A
participação dos planos nas fases está implementada e testada nas fontes
posteriores, mas permanece desativada na prévia 05, junto às integrações nativas.

Fontes do perfil, consultadas em 06/12/2026:

- https://jlcpcb.com/capabilities/pcb-capabilities
- https://jlcpcb.com/blog/tssop-package-guide

## DFM avançado e camadas — etapas seguintes

- Ampliar o perfil JLCPCB versionado já existente, com máscara escolhida pelo
  usuário, para cobrir espessura, empilhamento e processos ainda não verificados.
  Fonte: https://jlcpcb.com/capabilities/pcb-capabilities
- Ampliar a comparação original/perfil/valor efetivo para as regras adicionais,
  preservando a escolha do usuário e as restrições elétricas específicas.
- Diferenciar limites de fabricação de recomendações de projeto. Sem informação
  de máscara/footprint, apresentar “não verificado”, nunca “aprovado”.
- Aplicar espaçamentos específicos por tipo de objeto, em lugar da redução
  conservadora atual a um afastamento global.
- Ampliar a validação das políticas de camadas já implementadas para placas reais
  de maior porte e topologias complexas.
- Ampliar a validação da integração KiCad já implementada em projetos maiores,
  preservando a prova por conteúdo, o orçamento por fase e os originais.
- Implementar o adaptador **EasyEDA Pro**. SES continua para trilhas e vias;
  novas zonas e regras dependem do formato nativo e do preenchimento. A publicação
  dos bytes provados no KiCad já está implementada; não implica suporte EasyEDA.

## Memória e desempenho — alteração medida

### Heap inicial e reconstrução de caminhos

O heap inicial da busca A* foi reduzido de quatro entradas por nó para uma.
Continua crescendo e repetindo a busca quando faltar espaço; não foi reduzido
o conjunto de caminhos permitido. Os testes com kernel compilado e Python
compararam caminhos completos, custos e alcance, incluindo estouro forçado
do heap, e passaram em conjunto com os testes existentes de busca: **15 testes**.

Benchmark sintético de uma camada, com 80 buscas por rodada, congestão,
cinco repetições aquecidas e a primeira execução registrada separadamente:

| Pads | Buffers NumPy antes | Buffers NumPy depois | Mediana antes | Mediana depois |
| ---: | ---: | ---: | ---: | ---: |
| 25 | 4.390.221 bytes | 1.798.221 bytes | 0,021558 s | 0,021851 s |
| 144 | 21.354.273 bytes | 8.746.593 bytes | 0,117969 s | 0,115488 s |
| 400 | 56.066.121 bytes | 22.964.361 bytes | 0,245326 s | 0,267588 s |

A redução foi de **59,04% nos buffers NumPy retidos da busca**, medida por
`nbytes`, com hashes dos caminhos iguais. Não é redução de 59,04% da memória
total do aplicativo, do pico de RAM ou do RSS. Não houve expansão do heap
nessas amostras. Não se alega ganho de CPU: o caso de 400 pads teve mediana
aproximadamente **9% mais lenta**, com intervalos das repetições sobrepostos.
A primeira rodada de 25 pads levou 0,281157 s e ficou separada das medianas,
pois inclui custos iniciais de carregamento/cache do kernel.

Essa redução do heap foi a primeira alteração de armazenamento. As mudanças
posteriores em slots, preparação de pares e admissão de recursos estão abaixo.
Permanecem entradas duplicadas no heap, buffers de alcance e cópias entre
camadas/processos. As medições não garantem desempenho para toda placa real.

Nas fontes posteriores à prévia 03, a reconstrução deixa de descartar rotas
com 8.192 ou mais passos. O buffer começa pequeno, cresce conforme a cadeia
e é limitado pelo número de nós visitados; índices inválidos e ciclos são
recusados. Casos com 8.192 e 9.000 passos foram decodificados integralmente nos
caminhos compilado e Python. Na cadeia de 128 passos, o buffer temporário
medido passou de 65.536 para 512 bytes. Isso não representa a memória total
da busca e não remove o limite de fios por porta.

A medição de serialização do cache de planos nativos encontrou 1.369.232 bytes
por cópia na placa HackRF e 803.084 na ColdFire. São bytes serializados do modelo,
não pico de RAM. Essa medição não constitui otimização de IPC nem ganho de CPU;
as cópias ainda existem e seu custo entra na admissão estimada por orçamento.

### Slots de armazenamento adaptativos — medição anterior

Na primeira etapa, o workspace reservava **1, 2, 4, 8 ou 16 posições por half-edge**, conforme a
ocupação observada. Cresce antes de iniciar uma busca e mantém o stride já
atingido. Cada `Reach` conserva seu próprio codec, inclusive após crescimento
ou reconstrução das tabelas. Custos, caminhos e desempates da busca permanecem
iguais. Essa medição antecede a remoção do limite lógico `HARD_WIRE_CAP = 15`
descrita a seguir; os números abaixo não medem a nova representação da
vizinhança de redes.

O benchmark existente foi reutilizado com `--slots`: uma camada, 80 consultas
por rodada e cinco repetições aquecidas. Todos os hashes de caminhos/custos
foram iguais entre armazenamento fixo e adaptativo.

| Pads | Buffers iniciais com 16 slots | Buffers iniciais adaptativos | Buffers finais em ambos |
| ---: | ---: | ---: | ---: |
| 25 | 1.798.221 bytes | 299.721 bytes | 1.798.221 bytes |
| 144 | 8.746.593 bytes | 1.457.778 bytes | 8.746.593 bytes |
| 400 | 22.964.361 bytes | 3.827.406 bytes | 22.964.361 bytes |

A redução inicial foi aproximadamente **83,33% nesses buffers**. A média das
amostras após cada consulta caiu entre aproximadamente 32% e 40%; não é média
ponderada por tempo nem RSS. Os três casos congestionados chegaram a 16 slots,
portanto **não houve redução dos buffers retidos ao final**. As medianas de
tempo não demonstram ganho consistente de CPU. A evidência está em
`work/adaptive-slots-benchmark.json`; 80 regressões do motor e 10 integrações
selecionadas passaram (`adaptive-slots-tests.xml` e
`adaptive-slots-integration.xml`, em `work`).

### Capacidade topológica dinâmica

As posições por passagem agora crescem em potências de dois conforme a ocupação,
sem o limite artificial de 15 fios nem um substituto de 63 fios. A representação
de vizinhança da mesma rede deixou de usar uma máscara inteira de 64 bits e usa
uma tabela de bytes. Busca compilada e Python usam a mesma representação.
As operações de flip, replay e criação/remoção de sites preservam essa capacidade.
O ajuste das saídas dos pads também respeita a capacidade física disponível,
sem o antigo bloqueio por quantidade de fios.

O crescimento ocorre antes da busca. Um `Reach` retido conserva seu codec,
e os buffers antigos só são substituídos depois de todas as novas alocações
terem sucesso. O orçamento de memória e a capacidade dos índices int32 continuam
valendo; ultrapassá-los produz uma falha de recursos explícita, sem truncar
silenciosamente a ocupação. Uma passagem muito ocupada ainda aumenta a reserva
da camada inteira. Uma representação por passagem pode ser avaliada futuramente.

Foram aprovados 47 testes de busca e capacidade dinâmica em 4,16 s
(`work/dynamic-slots-search.xml`): ocupação real de 70 fios, vizinhança da mesma
rede acima da posição 63, comparação entre Python/Numba e pré-reserva de 128
posições, `Reach` retido, flip, sites, replay/undo e recusa de índices int32 antes
da alocação. O teste de saída de pad confirma tanto a recusa sem espaço físico
quanto a aceitação do 71º fio quando existe espaço. Isso verifica as mudanças;
não representa ganho medido de velocidade de uma placa inteira.

A regressão integrada posterior teve **132 aprovações em 438,35 s**, sem
falhas (`work/dynamic-slots-integration.xml`), cobrindo estado, sites, camadas,
roteador e recursos. A execução em processo separado com
`WEAVEENGINE_NO_NUMBA=1` teve cinco aprovações e três casos que exigem Numba
ignorados (`work/dynamic-slots-python.xml`). Os resultados dessas seleções
se sobrepõem aos testes de recursos e não devem ser somados como casos únicos.

### Preparação exata de pares e MST esparsa

A preparação de pares deixou de construir matrizes de distâncias `N × N` e
`K × K`. A árvore mínima usa arestas da triangulação Delaunay e Kruskal com os
grupos ligados por cobre fixo previamente contraídos. Pontos coincidentes,
colineares ou falhas de triangulação usam Prim sobre distâncias implícitas:
memória linear, com tempo quadrático no pior caso. Não há aproximação KNN nem
perturbação das posições dos pads. Os empates têm ordem canônica explícita.

Cobre fixo e pads que se tocam são representados por florestas de conectividade,
sem materializar todos os pares de cada grupo. A alcançabilidade é propagada
por componente em uma passagem. Restrições de camada e regras não mudaram.

Seis workloads, com 300, 1.000 e 2.500 pads, com e sem grupos fixos, foram
comparados em três repetições aquecidas. Os pares e distâncias tiveram hashes
idênticos ao algoritmo denso. Resultados sem grupos fixos:

| Pads | Mediana densa | Mediana esparsa | Pico rastreado denso | Pico rastreado esparso |
| ---: | ---: | ---: | ---: | ---: |
| 300 | 0,023676 s | 0,004392 s | 3.873.073 bytes | 119.532 bytes |
| 1.000 | 0,238950 s | 0,013619 s | 42.206.498 bytes | 447.938 bytes |
| 2.500 | 1,962534 s | 0,035422 s | 262.925.354 bytes | 1.148.152 bytes |

Com grupos fixos e 2.500 pads, as medianas foram 1,128948 s e 0,036201 s;
os picos rastreados foram 186.372.569 e 1.016.421 bytes. Os tempos foram medidos
sem rastreamento; `tracemalloc` inclui buffers NumPy, mas não todas as alocações
nativas do Qhull e não mede RSS. São ganhos da preparação da MST, não do tempo
total de roteamento. Evidência: `work/mst-preparation-benchmark.json`;
17 regressões e integrações passaram em `work/mst-preparation-final.xml`.

## Admissão de CPU e RAM — implementada nas fontes

`resources.py` e o controle de paralelismo admitem tarefas segundo uma estimativa
de pico. O orçamento automático é o menor entre **40% da RAM física e
60% da RAM disponível**. O campo `memory_limit_mb`, em MiB, permite orçamento
manual; zero seleciona o automático. Quando a RAM não pode ser detectada, o
fallback de 1 GiB é informado, sem inventar valores medidos.

- A estimativa de busca considera mapas existentes e capacidade atual, usando
  `Tables.estimate_bytes` para o tamanho dos arrays, uma expansão de heap de
  4× com buffers antigos ainda vivos, objetos Python/GEOS, coordenadores,
  validação e cópias de checkpoints. Não pressupõe um máximo de 16 posições.
  A busca serial também passa pela admissão.
- Cada lote divide o orçamento restante em cotas fixas por trabalhador. Antes
  da criação de tabelas e de cada ampliação de posições ou heap, a admissão
  considera memória atual do processo, buffers retidos de outras camadas e
  coexistência dos buffers antigos/novos. A checagem também vale dentro dos
  trabalhadores e de execução serial aninhada. Uma recusa deixa os buffers
  anteriores intactos; `MemoryError` é convertido em falha de recursos.
- Reduz-se a quantidade de trabalhadores simultâneos, preservando a lista
  ordenada de variantes, o esforço solicitado e a semântica de `portfolio=0`.
  Paralelismo aninhado é suprimido. No modo por fases, reserva-se uma CPU para
  validação; com uma única CPU disponível/solicitada, o produtor aguarda a
  confirmação do validador antes de continuar.
- A espera por RAM consulta cancelamento e prazo a cada 50 ms. Um orçamento
  que não comporta sequer uma tarefa é recusado imediatamente. No modo por
  fases, a recusa conserva o último checkpoint validado e informa
  `resource_limit`. A espera por RAM disponível termina após dois segundos de
  pressão persistente, inclusive quando a fase só tem meta percentual.
- A fila de servidor comporta dois itens no fluxo com orçamento. Cópias em
  bytes são estimadas; ainda não há reserva transacional por byte. Eventos e
  `result.stats.resources` informam orçamento, estimativas, trabalhadores
  efetivos e motivos da limitação.

Os contratos, correções da revisão e testes de execução real estão registrados
em `work/resources-admission-handoff.json`. Na integração de capacidade e
recursos, 40 testes passaram e três exclusivos de POSIX foram ignorados no
Windows. Depois de acrescentar dois casos que recusam crescimento antes de
alocar e verificam que os buffers ficaram intactos, os 23 testes de recursos
passaram. Esses resultados se sobrepõem; não devem ser somados.
A admissão está concluída nesta
etapa, mas **não é teto rígido de RSS, commit, memória privada ou uso de CPU**.
O crescimento de tabelas/heap é verificado antes da alocação, mas fragmentação,
outros arrays, alocadores externos e threads internas de bibliotecas podem
superar as estimativas. Cotas fixas não emprestam saldo entre trabalhadores;
uma recusa encerra a busca preservando o checkpoint, sem reiniciar as variantes.
A medição atual não
agrega o pico da árvore inteira de processos. Com meta de tempo, mudar a
concorrência pode mudar quais resultados chegam a tempo, embora a lista lógica
de alternativas e as verificações permaneçam preservadas.

## Memória e desempenho — etapas seguintes

- Avaliar armazenamento por passagem, pois uma passagem muito ocupada ainda
  eleva a reserva de toda a camada, embora o limite artificial de 15 fios tenha
  sido removido.
- Avaliar fila de prioridade sem entradas duplicadas; reduzir reinícios e cópias.
- Reutilizar buffers e processos no Windows e compartilhar dados imutáveis;
  estruturas mutáveis permanecem privadas. A supressão de pools aninhados já
  está implementada.
- Evoluir da admissão anterior a cada crescimento para reservas compartilhadas e filas em bytes,
  medição agregada de processos e, se necessário, imposição de limite pelo SO.
  Não apresentar o orçamento atual como teto rígido de RAM.
- Geometria/DRC incremental por região com invalidação por versão; validação final
  completa e checkpoints que não regridam em conexões válidas.
- Comparar original e modificado nas placas reais e sintéticas, com cinco
  repetições aquecidas e primeira execução separada. Medir tempo, memória,
  conectividade, violações, cobre e vias. Publicar regressões também.

## Validação e distribuição

Após desativar as integrações CAD e integrar a capacidade dinâmica com a
admissão de memória, **103 testes passaram em 79,91 s** na seleção de sessão,
execução, conectividade exportada, exportação de políticas de camadas e DFM
(`work/core-release-integration.xml`). Incluem subprocessos reais de roteamento
e cancelamento. A interface/configuração teve 66 aprovações em
`work/native-disabled-gui.xml`; a sessão com configuração nativa antiga e os
contratos preservados tiveram 17 aprovações em `cad-deferred-session.xml`.
Uma revisão pontual adicional de 12 casos confirmou bloqueio de exportação,
escolha de regras, metas OR e piso Razoável. Não é uma nova execução integral
de todas as suítes históricas nem um benchmark geral de placas.

Na prévia 05, o executável recebe uma verificação própria por self-test da GUI,
com abertura, roteamento e exportação SES, seguida de releitura independente
do resultado. O manifesto compara módulos empacotados às fontes e registra
o hash do executável. Resultados dessa distribuição ficam em `BUILD-INFO.json`
e na pasta `validacao/` do pacote; não se confundem com os testes históricos
das prévias anteriores. Fontes GPL e licenças das dependências acompanham a
distribuição. As prévias anteriores e o ZIP original permanecem intactos.
Não apresentar pendências como implementadas nem testes sintéticos como
garantia para toda placa.
