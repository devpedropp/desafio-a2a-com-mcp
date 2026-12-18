# A Ponte: agente A2A com MCP por dentro

Entrega do desafio "A Ponte" (MBA Engenharia de Software com IA, curso de MCP e A2A).

Dois processos Python separados:

| Processo | Porta | Endpoint | O que é |
|---|---|---|---|
| `servidor-mcp/servidor.py` | `7301` | `/mcp` (Streamable HTTP, MCP `2026-07-28`) | Servidor MCP com `listar_salas`, `consultar_disponibilidade`, `reservar_sala` e o resource `politica://uso`. SDK oficial `mcp` 2.3.0 (`MCPServer`) |
| `agente/agente.py` | `7300` | `/a2a` (JSON-RPC, A2A `1.0`) e `/.well-known/agent-card.json` | Agente A2A (`a2a-sdk` 1.4.1) que, por dentro, é host MCP e fala com o servidor por HTTP |

O agente não usa LLM: interpreta o pedido em formato fixo por expressão regular e decide por regra.

```
.
├── pyproject.toml / uv.lock     versões travadas (mcp==2.3.0, a2a-sdk[http-server]==1.4.1, httpx==0.29.0)
├── servidor-mcp/
│   ├── servidor.py              tools, resource, regras, MRTR, selo do requestState
│   └── log_http.py              log de cada request no stderr (método, id, traceparent)
└── agente/
    ├── agente.py                Agent Card, rotas A2A, DefaultRequestHandler, InMemoryTaskStore
    ├── ponte.py                 AgentExecutor: Task A2A <-> tools/call MCP (a ponte)
    └── cliente_mcp.py           host MCP: requests com _meta, headers espelhados e traceparent
```

## Como rodar

Pré-requisitos: Python 3.10 ou superior e [uv](https://docs.astral.sh/uv/getting-started/installation/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`).

A partir de um clone limpo:

```bash
git clone <url-deste-fork> desafio-a2a-com-mcp
cd desafio-a2a-com-mcp
uv sync                                   # cria .venv com as versões do uv.lock
```

**Terminal 1: servidor MCP.** A chave de integridade do `requestState` vem de `REQUEST_STATE_SECRET` (mínimo 32 bytes de aleatoriedade). Gere uma sua e exporte no terminal do servidor. Nunca versione o valor.

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run python servidor-mcp/servidor.py
```

O stderr desse terminal é o log de requests: uma linha por request, com `method`, `id`, `name`/`uri`, `retry=sim` quando o `tools/call` traz `requestState`, o `traceparent` do `_meta` e o status HTTP. Para testar o restart com um `requestState` ainda válido, reinicie o servidor **no mesmo terminal**, com a mesma `REQUEST_STATE_SECRET` exportada (Ctrl+C e o mesmo `uv run python servidor-mcp/servidor.py`). Se o processo subir sem a variável, ou com menos de 32 bytes, ele se recusa a iniciar e mostra como gerar a chave.

**Terminal 2: agente.**

```bash
uv run python agente/agente.py
```

**Terminal 3: validador** (com os dois processos recém-iniciados):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Variáveis opcionais, com os padrões do enunciado: `MCP_HOST`/`MCP_PORT` (`127.0.0.1`/`7301`) no servidor; `AGENTE_HOST`/`AGENTE_PORT` (`127.0.0.1`/`7300`), `AGENTE_URL` (URL pública anunciada no card) e `MCP_URL` (`http://127.0.0.1:7301/mcp`) no agente.

Sem `uv`, dá para usar um venv comum: `python3 -m venv .venv && .venv/bin/pip install "mcp==2.3.0" "a2a-sdk[http-server]==1.4.1" "httpx==0.29.0"` e trocar `uv run python` por `.venv/bin/python` nos comandos acima.

Exemplo manual (passo 7 do fluxo do avaliador):

```bash
curl -s -X POST http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' \
  -d "$(python3 -c "import json;print(json.dumps(json.load(open('exemplos/wire/08-a2a-send-message.json'))['request']['body']))")"
# -> TASK_STATE_INPUT_REQUIRED com "alternativas: sala-fusca, sala-mirante"

curl -s -X POST http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{
  "jsonrpc":"2.0","id":2,"method":"SendMessage","params":{"message":{
    "messageId":"msg-2","role":"ROLE_USER","parts":[{"text":"escolha=sala-mirante"}],"taskId":"<id da Task>"}}}'
# -> TASK_STATE_COMPLETED com o artifact "reserva"
```

## Onde a ponte acontece

A ponte inteira mora em `agente/ponte.py`, no `ExecutorDeReserva` (o `AgentExecutor` do a2a-sdk). O `input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED` em `_tratar_resultado` (`agente/ponte.py:198-209`). Quando o `tools/call` devolve um `InputRequiredResult`, o agente pega a única entrada de `inputRequests`, lê o `enum` (ou `const`) de `requestedSchema.properties.sala` e guarda num `Pausa` ligado ao id da Task, no dicionário `self.pausas`: os argumentos originais, a chave atribuída pelo servidor, o `requestState` sem abrir, as alternativas e o trace-id. Depois publica a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem exata `alternativas: <ids>`. O `requestState` volta para o servidor em `_continuacao` (`agente/ponte.py:160-187`). O `SendMessage` com `taskId` e `escolha=<id>` (ou `escolha=recusar`, que vira `action: decline`) busca a `Pausa` daquela Task e repete o mesmo `tools/call reservar_sala` com os argumentos originais, `inputResponses` sob a mesma chave e o `requestState` ecoado byte a byte (`agente/ponte.py:174-181`). O id de JSON-RPC é novo, porque `ClienteMCP` numera os requests com um contador do processo (`agente/cliente_mcp.py:62`). Uma escolha fora do `enum` não chega ao servidor: a Task continua pausada e repete a mesma linha de alternativas. Do lado do servidor, quem transforma conflito em pergunta é o resolver `escolha_de_sala` (`servidor-mcp/servidor.py:191`). Ele devolve um `Elicit`, e o SDK responde `input_required` em vez de chamar o cliente, porque não há canal de volta. No retry, o SDK confere a resposta contra a pergunta selada e injeta o resultado em `reservar_sala` (`servidor-mcp/servidor.py:213`).

## Decisões técnicas

**Proteção do `requestState`.** Uso o utilitário do próprio SDK, `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)` (`servidor-mcp/servidor.py:161`), que o `MCPServer` instala como middleware `RequestStateBoundary`. O token é AES-256-GCM (AEAD), com chave derivada por HKDF-SHA256 do segredo: cifrado e autenticado, então qualquer caractere trocado falha na tag GCM. Dentro do envelope selado vão `iat`/`exp`, o método, o nome da tool, um digest dos `arguments`, a audiência (`central-de-salas`) e o estado do resolver (a resposta já validada e o digest da pergunta feita). Falha de verificação, expiração, audiência ou divergência de argumentos dão `-32602` (`Invalid or expired requestState`) com HTTP 400, e o motivo real vai só para o log do servidor. Argumentos adulterados no retry são rejeitados pelo digest: a primeira das duas saídas aceitas pelo enunciado. Como o pedido é reconstruído dos argumentos que o digest selado prova serem os originais, mais as respostas gravadas no próprio token, o servidor não guarda nada entre o `input_required` e o retry. Basta a mesma chave para um retry funcionar depois de um restart. Não há segredo no código: sem `REQUEST_STATE_SECRET` com pelo menos 32 bytes, o servidor não sobe. O `bind_principal` está desligado porque o desafio não tem autenticação.

**Validade.** 10 minutos (`TTL_REQUEST_STATE = 600`, dentro da faixa de 5 a 30). Uma Task pausada por mais tempo que isso recebe `-32602` na continuação e termina em `TASK_STATE_FAILED`.

**Onde fica o estado das Tasks.** No agente, em memória:

- as Tasks (estado, histórico e artifacts) ficam no `InMemoryTaskStore` do a2a-sdk;
- o estado de pausa (`Pausa`, com o `requestState` opaco) fica em `ExecutorDeReserva.pausas`, um `dict` por id de Task. Por isso duas Tasks pausadas ao mesmo tempo não trocam de estado.

Um restart do agente perde as Tasks. Um restart do servidor MCP, não, porque o estado do MRTR viaja no token. O `requestState` não sai do agente: não aparece no card, no artifact nem em nenhuma mensagem A2A.

**Sem sessão.** O servidor usa o transporte de request único da revisão `2026-07-28`, sem `initialize` e sem `Mcp-Session-Id`. O SDK rejeita com `-32602`/HTTP 400 todo request sem `io.modelcontextprotocol/protocolVersion` ou `io.modelcontextprotocol/clientCapabilities`, e com `-32020` todo header que não bate com o corpo. A capability de elicitation é checada a cada request: o conflito vindo de quem não declarou `elicitation.form` recebe `-32021` com `data.requiredCapabilities` e HTTP 400.

**Regras de domínio, só no servidor.** Ordem das validações: sala inexistente, intervalo invertido ou vazio, janela de 08:00 a 20:00 em `-03:00` (início e fim, no mesmo dia), duração máxima de 2h. Conflito é sobreposição estrita (`a.inicio < b.fim && b.inicio < a.fim`). As alternativas são salas livres com capacidade maior ou igual à pedida, ordenadas por `(capacidade, id)`, no máximo 3. O schema da elicitation é gerado por pedido, com `Literal[...]`: `enum` com duas ou mais alternativas, `const` com uma. `consultar_disponibilidade` usa a mesma função `validar` da reserva. Se a sala escolhida for ocupada entre a pergunta e o retry, o resolver gera outra pergunta com alternativas diferentes, cujo digest não bate com o selado. O SDK então descarta a resposta antiga e o agente pausa de novo.

**Agente como host MCP.** `agente/cliente_mcp.py` é um cliente JSON-RPC fino sobre `httpx`, e as respostas são validadas com os tipos do SDK (`mcp_types.ListToolsResult`, `CallToolResult`, `InputRequiredResult`). Não uso o `Client` de alto nível do SDK porque (a) ele só declara elicitation quando recebe um callback e declara `form` e `url` juntos (`mcp/client/session.py`, `_build_capabilities`), e o contrato pede exatamente `{"elicitation": {"form": {}}}`; e (b) com o callback ele responde a elicitation sozinho e a Task nunca pausaria. Todo request leva no `_meta` `protocolVersion`, `clientInfo`, `clientCapabilities` e, quando a chamada A2A trouxe `traceparent`, um `traceparent` com o mesmo trace-id e span-id novo. Nos headers vão `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name` (em `tools/call` e `resources/read`). A cada Task o agente faz `tools/list` (descoberta em runtime: a Task falha se `reservar_sala` não estiver na lista), lê `politica://uso` para extrair a versão da primeira linha (que vai para o campo `politica` do artifact) e só então chama a tool. O agente também registra no stderr cada request que emite.

**Mapeamento de resultados para a Task.** `complete` com reserva vira artifact `reserva` e `TASK_STATE_COMPLETED`. `complete` com `isError: true` vira `TASK_STATE_FAILED`, com o texto exato da tool (o SDK prefixa `Error executing tool reservar_sala:`, o que o enunciado aceita). `complete` com `reservado: false` (recusa) vira `TASK_STATE_CANCELED`. Erro de JSON-RPC, ou o servidor MCP fora do ar, vira `TASK_STATE_FAILED` com a mensagem do erro. Pedido fora do formato fixo também vira `TASK_STATE_FAILED`.

**Adaptações ao a2a-sdk, documentadas em vez de contornadas no protocolo:**

- O a2a-sdk 1.4.1 lê a versão do header `A2A-Version` e, quando ele falta, assume `0.3` (`a2a/utils/version_validator.py`: *"If the header is missing or empty, it is interpreted as `constants.PROTOCOL_VERSION_0_3`"*). Aí recusa os métodos da v1.0, e o validador não envia esse header. Como o card declara `1.0` como única interface, o `ContextoV1` (`agente/agente.py`) trata request sem o header como `1.0`. Um header explícito continua valendo.
- O `TaskManager` do SDK só move `status.message` para o `history` na transição seguinte, então a mensagem de um estado terminal nunca chegaria ao histórico. Em estado terminal, o `Publicador` (`agente/ponte.py:74`) publica a mensagem primeiro num status WORKING e depois no próprio estado terminal. Assim a mensagem (por exemplo `Sala inexistente: sala-inexistente`) fica no `history` e em `status.message`. A pausa usa uma única transição, e a pergunta entra no histórico quando a continuação chega.
- `SendMessage` para Task em estado terminal é recusado pelo próprio `DefaultRequestHandler` com erro `-32004` (`UnsupportedOperationError`), e Task inexistente dá `-32001`.

## Saída do validador

Última execução, com os dois processos recém-iniciados a partir de um clone limpo:

```
trace-id desta execucao: ce614d4343ed978d9f3d66e9c88d2dfc
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

Trecho do stderr do servidor MCP na mesma execução (passos 5 e 6 do fluxo do avaliador). As linhas com id numérico são do agente: `tools/list` (id 1) vem antes do primeiro `tools/call` (id 3), todas carregam o trace-id impresso pelo validador (`ce614d4343ed978d9f3d66e9c88d2dfc`), e o par da reserva que passou pela pausa é o `tools/call` id 6 (original) e o id 7 (`retry=sim`).

```
[mcp 2026-12-18T16:44:56.281+00:00] method=tools/list id=1 traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-0a02d2b2acdbc3ed-01 http=200
[mcp 2026-12-18T16:44:56.285+00:00] method=resources/read id=2 uri=politica://uso traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-a52309c9395f7417-01 http=200
[mcp 2026-12-18T16:44:56.287+00:00] method=tools/call id=3 name=reservar_sala traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-83b3202ad87fb282-01 http=200
[mcp 2026-12-18T16:44:56.293+00:00] method=tools/list id=4 traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-74c6053588a65394-01 http=200
[mcp 2026-12-18T16:44:56.295+00:00] method=resources/read id=5 uri=politica://uso traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-f4edbe18cc9f1f10-01 http=200
[mcp 2026-12-18T16:44:56.297+00:00] method=tools/call id=6 name=reservar_sala traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-5d8dc58ad488356c-01 http=200
[mcp 2026-12-18T16:44:56.303+00:00] method=tools/call id=7 name=reservar_sala retry=sim traceparent=00-ce614d4343ed978d9f3d66e9c88d2dfc-2fae0f7e6819b3bf-01 http=200
```
