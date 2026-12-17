# A Ponte: um agente A2A com MCP por dentro

Dois processos que conversam por HTTP:

- **`servidor-mcp/`**: servidor MCP (revisão `2026-07-28`) com as salas, a política de uso e a reserva.
- **`agente/`**: agente que é host MCP por dentro e servidor A2A v1.0 por fora.

Quando a sala pedida está ocupada, o servidor MCP termina a resposta pedindo uma escolha. O agente pausa a Task, devolve a pergunta ao cliente A2A e, quando a resposta chega, repete a chamada original.

```mermaid
sequenceDiagram
    participant C as Cliente A2A
    participant A as Agente (:7300)
    participant S as Servidor MCP (:7301)
    C->>A: SendMessage "reservar sala=..."
    A->>S: server/discover, tools/list, resources/read
    A->>S: tools/call reservar_sala (id 1)
    S-->>A: input_required + requestState
    Note over A: guarda o requestState na Task
    A-->>C: TASK_STATE_INPUT_REQUIRED "alternativas: ..."
    C->>A: SendMessage "escolha=sala-fusca" (mesma Task)
    A->>S: server/discover, tools/list
    A->>S: tools/call reservar_sala (id 2) + inputResponses + requestState
    S-->>A: complete
    A-->>C: TASK_STATE_COMPLETED + artifact "reserva"
```

## Como rodar

Precisa de Python 3.10 ou superior. Os comandos partem da raiz de um clone limpo.

Instale as dependências, uma vez só:

```bash
python3 -m venv .venv
.venv/bin/pip install -c constraints.txt .
```

**Terminal 1, servidor MCP** (porta `7301`). Gere uma chave e suba o processo:

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
.venv/bin/python servidor-mcp/server.py
```

Para reiniciar o servidor sem invalidar as Tasks pausadas, use o mesmo terminal, porque a chave precisa ser a mesma. Sem a variável, ou com menos de 32 bytes, o servidor não sobe.

**Terminal 2, agente** (porta `7300`):

```bash
.venv/bin/python agente/agent.py
```

**Terminal 3, validador**, com os dois processos recém-iniciados:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

As portas podem mudar por variável de ambiente: `MCP_PORT` no servidor, `AGENT_PORT` e `MCP_URL` no agente.

### Testes extras

Cobrem o que o validador deixa de fora, como reiniciar o servidor com a Task pausada e adulterar o `requestState` caractere por caractere. Sobem os próprios processos, nas portas `22510` e `22511`:

```bash
.venv/bin/python -m unittest tests/test_bridge.py -v
```

### O que olhar no stderr do servidor MCP

Cada request vira uma linha JSON. Este é o trecho de uma reserva que passou pela pausa (`capabilities` omitido para caber):

```
[mcp] {"method": "server/discover", "id": "req-2bd86bd840ed", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": null, "retry": false}
[mcp] {"method": "tools/list", "id": "req-ceab757a6890", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": null, "retry": false}
[mcp] {"method": "resources/read", "id": "req-ba143c2436c2", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": "politica://uso", "retry": false}
[mcp] {"method": "tools/call", "id": "req-403d0a15d81c", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": "reservar_sala", "retry": false}
[mcp] {"method": "server/discover", "id": "req-078d808fdc8e", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": null, "retry": false}
[mcp] {"method": "tools/list", "id": "req-56e270b301c6", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": null, "retry": false}
[mcp] {"method": "tools/call", "id": "req-11403d6b9ff2", "traceparent": "00-8ca6f5de8be4086d72b1ef7e34c961c8-ea2da6ec08f252c2-01", "target": "reservar_sala", "retry": true}
```

Os dois `tools/call` são a chamada inicial e o retry, com ids diferentes. O `requestState` nunca vai para o log, só a informação de que veio (`retry`).

## Onde a ponte acontece

**Do MCP para o A2A:** em [`agente/bridge.py`](agente/bridge.py), o método `_translate` recebe o resultado do `tools/call`. Se ele é um `InputRequiredResult`, `_read_question` guarda a chave do `inputRequests`, as opções e o `requestState` em uma `Pause`, e `_pause` leva a Task a `TASK_STATE_INPUT_REQUIRED` com a linha `alternativas: ...`.

**Do A2A de volta para o MCP:** no mesmo arquivo, `accept_choice` transforma `escolha=<valor>` em `accept` ou `decline`, e `resume` repete o `tools/call` com os argumentos originais, um id novo, o `inputResponses` na mesma chave e o `requestState` como veio. Do outro lado, `_resume`, em [`servidor-mcp/server.py`](servidor-mcp/server.py), reconstrói o pedido a partir do estado selado e conclui a reserva.

## Decisões técnicas

**Proteção do `requestState`.** Uso o `RequestStateSecurity` do SDK, que cifra e autentica o conteúdo com AES-256-GCM, com a chave derivada de `REQUEST_STATE_SECRET`. O selo também fica preso à tool e aos argumentos da chamada original: se o retry chega com outros argumentos, é recusado com `-32602`. Mesmo assim, o servidor só usa o que veio selado.

**Validade.** Dez minutos. É tempo para uma pessoa escolher a sala sem que uma pergunta velha continue valendo.

**O servidor não guarda nada entre a pergunta e o retry.** O pedido e as alternativas oferecidas viajam no `requestState`, por isso o retry funciona depois de um restart. Se a alternativa escolhida for ocupada durante a pausa, o servidor pergunta de novo, e a Task volta a pausar com a lista atualizada.

**MRTR escrito direto na tool.** O SDK tem o `Resolve`, que faria o ciclo sozinho, mas ele recalcula a pergunta a cada rodada. Depois de um restart, o conflito que existia só em memória some, e a reserva sairia na sala original em vez da escolhida pela pessoa. Com o pedido e as alternativas no estado, a escolha é respeitada.

**Estado das Tasks.** Em um dicionário na memória do agente. Cada Task guarda a própria `Pause`, então duas Tasks pausadas não trocam de `requestState`. A `Pause` fica fora de tudo que é devolvido ao cliente A2A e é apagada quando a Task termina.

**Uma sessão de cliente MCP por passo da Task.** No SDK `2.3.0`, um POST que falha encerra o transporte inteiro. Com uma sessão única, uma queda do servidor MCP deixaria o agente inteiro sem cliente. Abrir uma por passo custa dois requests pequenos e isola a falha na Task.

**Ajustes no que o SDK envia.** O cliente do SDK declara `elicitation` com `form` e `url` juntos, e este agente só atende `form`. Um dispatcher em [`agente/mcp_host.py`](agente/mcp_host.py) corrige isso, acrescenta o `traceparent` e gera ids que não se repetem entre sessões.

**Servidor sem o caminho antigo com sessão.** Sem o header `MCP-Protocol-Version`, o SDK atende pelo protocolo anterior, que aceita request sem `_meta`. A borda HTTP em [`servidor-mcp/http_edge.py`](servidor-mcp/http_edge.py) leva esses casos ao caminho atual, que os recusa com `-32602`.

**A2A escrito à mão.** São dois métodos JSON-RPC sobre Starlette, que já vem com o SDK do MCP. `CancelTask`, `ListTasks`, streaming e push notification estão fora do escopo e respondem com erro. O header `A2A-Version` é opcional, porque os exemplos do desafio não o enviam.

## Saída do validador

Última execução, em Python 3.12, com os dois processos recém-iniciados. O código de saída foi `0`.

```
trace-id desta execucao: 8ca6f5de8be4086d72b1ef7e34c961c8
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
