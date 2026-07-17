# Arquitetura e decisões de design

Este documento explica **por quê** o POC é assim. O [README](../README.md)
explica o que ele é e como rodar.

---

## 1. Três camadas, e por que elas são separadas

```
   cliente MCP  ──MCP/streamable-http──►  servidor MCP  ──HTTP+Bearer──►  API REST
   (sem LLM)         :8765/mcp              (adapter)        :8081        (dados)
                                                 │
                                            /metrics  /healthz
```

A separação não é cerimônia — cada fronteira paga um custo e compra algo:

**A API REST (`api.py`) não sabe o que é MCP.** É deliberadamente um FastAPI
comum, sem nenhum import de `mcp`. Ela representa o sistema que já existe na
sua empresa antes de alguém falar a palavra MCP.

> **Por que importa:** se você acoplar MCP ao seu backend, todo consumidor
> não-MCP (seu frontend, seus jobs, seu Grafana) passa a carregar essa
> dependência. O caminho certo é adaptar, não reescrever. Se amanhã o MCP for
> substituído por outro protocolo, você troca o adapter e a API não muda.

**O servidor MCP (`mcp_server.py`) não tem dados.** Ele traduz protocolo e
guarda a credencial da API upstream.

> **Por que importa:** é isso que torna o servidor seguro de expor. Quem fala
> MCP nunca vê o token da API — ele existe só no processo do servidor. Sem
> essa fronteira, você teria que distribuir a credencial do backend para cada
> cliente, e aí não há escopo que salve.

**O cliente (`client.py`) não tem modelo.** Um roteiro fixo, determinístico.

> **Por que importa:** isola o protocolo do raciocínio. Se o cenário quebra,
> o problema é seu servidor — não o modelo tendo um dia ruim. Depurar um
> servidor MCP através de um LLM é depurar duas coisas não-determinísticas ao
> mesmo tempo. Escreva o cliente burro primeiro; plugue o modelo depois.

---

## 2. Tools moldadas por tarefa, não por endpoint

Esta é a decisão de design que mais rende, e o erro mais comum.

A tentação é espelhar seus endpoints REST 1:1 em tools. Não faça isso. A API
tem `/v1/deploys`, `/v1/metrics/{service}` e `/v1/logs` — mas a pergunta que o
engenheiro de plantão realmente faz é **"por que o checkout quebrou?"**.

`correlate_deploy_with_errors` responde exatamente isso, em uma chamada:

- acha o deploy mais recente na janela;
- calcula erro e p99 **antes vs. depois** daquele timestamp;
- puxa amostras de log de ERROR do período;
- devolve um **veredito e um nível de confiança**, não só números.

Sem ela, o chamador precisaria orquestrar `get_deploys` + 2×`get_metrics` +
`query_logs`, fazer a aritmética de variação percentual e decidir sozinho o
que é significativo. Cada uma dessas etapas é uma chance de errar.

**A regra:** uma tool deve corresponder a uma *intenção* do usuário, não a uma
linha da sua tabela de rotas. Se o chamador precisa encadear três tools e
fazer conta para responder uma pergunta óbvia do domínio, essa pergunta merece
uma tool própria.

**O corolário, igualmente importante:** a tool precisa saber dizer "não". No
`auth-gateway`, a mesma tool responde *"nenhum deploy na janela — a causa está
em outro lugar"*. Um correlacionador que culpa todo deploy tem 100% de recall
e valor zero. O cenário do cliente roda esse controle de propósito.

---

## 3. Annotations não são decoração

```python
@mcp.tool(annotations=ToolAnnotations(
    title="Open incident", readOnlyHint=False, idempotentHint=False,
))
```

`readOnlyHint` é o que um cliente usa para decidir **se pede confirmação a um
humano**. É metadado que vira comportamento: 5 tools são read-only e podem
rodar sozinhas; `open_incident` pagina alguém às 3h da manhã e não pode.

`idempotentHint=False` diz que chamar duas vezes abre dois incidentes — ou
seja, um retry automático em cima de timeout tem consequência real.

Há um teste (`test_only_open_incident_is_marked_as_writing`) que trava isso.
Se alguém adicionar uma tool de escrita e esquecer a annotation, o teste
quebra — senão o prompt de confirmação some silenciosamente e ninguém percebe
até acontecer.

---

## 4. Tools vs. Resources vs. Prompts

Os três existem no POC porque servem a propósitos diferentes:

| Primitiva | É para | Exemplo aqui |
|---|---|---|
| **Tool** | Uma **ação** que o chamador executa | `query_logs`, `open_incident` |
| **Resource** | **Contexto** que o chamador lê | `obs://service/{name}/runbook` |
| **Prompt** | Um **workflow** reutilizável | `investigate_service` |

O runbook é material de referência — ninguém "executa" um runbook, você lê. Por
isso é resource e não tool. A regra prática: se a resposta à pergunta *"isso
muda alguma coisa ou só informa?"* for "só informa" e o conteúdo for
relativamente estável, é resource.

O prompt embute o workflow de triagem **no servidor**. Assim todo cliente que
conecta ganha a mesma sequência de investigação, em vez de cada um inventar a
sua. É onde mora o conhecimento operacional do seu time.

---

## 5. Transporte: streamable-http vs. stdio

O POC suporta os dois (`MCP_TRANSPORT`), mas eles não competem:

| | stdio | streamable-http |
|---|---|---|
| Modelo | 1 processo por cliente | serviço de rede |
| Uso | Claude Desktop, IDEs, CLI local | multiusuário, produção |
| Auth | herda o usuário do SO | precisa ser explícita |
| Escala | não escala | N réplicas atrás de LB |

**Para multiusuário, stdio é inviável** — é literalmente um processo por
cliente conectado.

O servidor roda com `stateless_http=True`. Sem afinidade de sessão, qualquer
réplica atende qualquer request, e você escala como qualquer serviço ASGI:
mais réplicas atrás de um load balancer comum. Sessão com estado forçaria
sticky sessions ou um backend de sessão compartilhado — complexidade que a
maioria dos servidores MCP não precisa.

---

## 6. Modelo de segurança: três camadas

**Camada 1 — autenticação no transporte.** `StaticTokenVerifier` valida o
token do cliente. Em produção você troca por um verificador de JWT contra o
JWKS do seu IdP; o contrato é o mesmo — devolver um `AccessToken` com escopos,
ou `None` para rejeitar.

**Camada 2 — escopos por tool.** `_require_scope("incidents:write")` roda
*antes* de qualquer escrita chegar na API. Um token read-only lê normalmente e
é bloqueado ao tentar escrever.

**Camada 3 — credencial do upstream fica server-side.** O token da API REST
vive só no processo do servidor MCP. Nenhum cliente o vê, nenhum cliente o
envia.

Comportamento verificado com `MCP_REQUIRE_AUTH=1`:

| Token | `list_services` | `open_incident` |
|---|---|---|
| nenhum | HTTP 401 | HTTP 401 |
| inválido | HTTP 401 | HTTP 401 |
| `mcp_readonly_token` (`obs:read`) | ✅ | ❌ bloqueado no escopo |
| `mcp_oncall_token` (+`incidents:write`) | ✅ | ✅ |

> **Nota:** a auth vem **desligada por padrão** para o demo rodar sem fricção.
> Isso é uma escolha de POC. Num serviço real, o default seguro é o inverso:
> ligada, e você desliga explicitamente em dev.

---

## 7. Erros devem ser acionáveis

```python
raise ValueError(f"unknown service '{service}' — call list_services first")
```

Não é `KeyError: 'checkout-ap'`. A mensagem **nomeia a correção**.

Relacionado, e mais sutil — a API devolve **404 para serviço inexistente, não
uma lista vazia**. Há um teste para isso
(`test_unknown_service_is_404_not_empty_list`), porque lista vazia é o modo de
falha que faz um agente reportar com confiança *"nenhum erro encontrado"* para
um serviço que **não existe**. Um erro alto é infinitamente melhor que um
sucesso silencioso e errado.

---

## 8. Observabilidade desde o dia 1 (e o bug que ela pegou)

O servidor MCP expõe `/metrics` (chamadas, erros e latência por tool) e
`/healthz` (liveness + alcance do upstream) em rotas HTTP normais — não como
tools MCP. De propósito: telemetria operacional tem que ser raspável pelo
monitoramento que você já tem, não ficar atrás de um protocolo que só cliente
MCP fala.

Isso não é teórico. Durante a construção deste POC, o `/metrics` mostrou:

```
TOOL                             CALLS   ERR      MEAN       P95
correlate_deploy_with_errors         2     0    64.2ms     8.3ms   ← p95 < média
```

**p95 abaixo da média é matematicamente impossível.** A causa era o cálculo de
percentil:

```python
ordered[int(len(ordered) * 0.95) - 1]   # n=2 → int(1.9) - 1 = 0 → retorna o MÍNIMO
```

O one-liner tentador está errado para n pequeno. A correção arredonda para
cima e faz clamp:

```python
k = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
```

O bug estava nos **dois** arquivos (API e servidor MCP). Está corrigido e
travado por três testes, incluindo um que verifica que o p95 nunca fica abaixo
da média para entrada monotônica.

**A lição:** sem o endpoint de métricas, esse bug ia direto para produção e
corromperia silenciosamente todo dashboard de latência. Um servidor MCP é um
serviço de produção como qualquer outro — se você não consegue ver quais tools
são chamadas, com que frequência e quão lentas, você não consegue operá-lo.

---

## 9. Dados determinísticos com uma história plantada

`data.py` usa seed fixa (`SEED = 1729`) e um `NOW` fixo. Toda execução produz
os mesmos números.

Mais importante: os dados **têm um incidente plantado**. `checkout-api v2.4.0`
sobe 3h antes de `NOW`, e a partir dali p99 e taxa de erro sobem — com uma
rampa de ~10 minutos, porque é assim que um rollout ruim se parece de verdade,
não um degrau.

Um teste (`test_the_regression_is_actually_in_the_data`) garante que a
regressão existe. Se ele quebrar, o demo é mentira: a tool de correlação não
teria o que encontrar e ninguém notaria que ela parou de funcionar.

**A lição para dados de teste:** dado sintético aleatório prova que seu código
roda. Dado sintético **com um sinal conhecido** prova que ele funciona.

---

## 10. O que este POC não é

Honestidade sobre os limites:

- **Sem persistência.** Dados vivem em memória; reiniciar zera os incidentes.
- **Tokens estáticos.** Real = JWT/OAuth 2.1 contra um IdP.
- **Sem rate limiting** nem quotas por cliente.
- **Sem tracing distribuído.** Um `trace_id` propagado do cliente até a API
  seria o próximo passo óbvio.
- **Métricas em memória**, não Prometheus/OTel. O formato do `/metrics` é JSON
  legível, não `text/plain` do Prometheus.
- **Thresholds da correlação são grosseiros** (`err_delta > 100`). Um sistema
  real compararia contra variância histórica, não contra constantes.
