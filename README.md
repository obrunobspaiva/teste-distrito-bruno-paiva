# Wallet Interview Challenge

Carteira Digital em Python com API REST (FastAPI + PostgreSQL), integração com gateway de
pagamento (Stripe) e agente de IA para consultas em linguagem natural (LangChain).

---

## Como rodar

```bash
cp .env.example .env        # preencha suas chaves de API
docker compose up --build   # sobe a API + PostgreSQL
```

A API sobe em `http://localhost:8000` e a documentação interativa em `http://localhost:8000/docs`.

O container roda `alembic upgrade head` antes de iniciar o uvicorn, então o schema é criado
automaticamente — `docker compose up` é o único comando necessário.

### Testes

A suíte roda sem nenhuma dependência no host:

```bash
docker compose --profile test run --rm tests
```

Para rodar localmente contra o banco de teste (porta 5433, isolado do banco de desenvolvimento):

```bash
docker compose --profile test up -d db-test
pytest -v
```

### Teste manual

**Coleção do Postman** — [docs/postman_collection.json](docs/postman_collection.json), 35
requisições cobrindo todos os fluxos, com asserções e os casos de erro esperados.

Importe e rode `1.2 Login` primeiro: ele guarda o JWT e as demais requisições já o usam. **Não há
segredo a configurar** — a API precisa apenas do token. O único ajuste é colar sua chave
publicável da Stripe (`pk_test_`) na requisição `3.2`, e ela é pública por design.

**Um depósito completo em um comando:**

```bash
python scripts/pagar.py 250.00                  # cria, paga na Stripe e credita
python scripts/pagar.py 100.00 --card recusado  # o caminho de falha
```

Um depósito só entra no saldo depois de três passos — criar, pagar, confirmar pelo webhook — e
parar no meio deixa a transação em `PENDING`. O script faz os três.

**Webhooks** ficam fora do Postman de propósito: assiná-los exige o segredo de assinatura, que não
deve sair do servidor. Use [scripts/webhook.py](scripts/webhook.py), que lê o `.env`:

```bash
python scripts/webhook.py <gateway_reference>            # confirma o pagamento
python scripts/webhook.py <gateway_reference> --forge    # assinatura inválida  -> 400
python scripts/webhook.py <gateway_reference> --age 400  # assinatura expirada  -> 400
```

O roteiro completo, cenário a cenário e com o que conferir em cada lugar (banco, Stripe e logs),
está em [docs/MANUAL_TESTING.md](docs/MANUAL_TESTING.md).

---

## Documentação

| Documento | Conteúdo |
|---|---|
| [docs/BUSINESS_SPEC.md](docs/BUSINESS_SPEC.md) | Regras de domínio, requisitos funcionais, especificação do agente |
| [docs/TECHNICAL_SPEC.md](docs/TECHNICAL_SPEC.md) | Stack, estrutura de projeto, padrões de design |
| [docs/MANUAL_TESTING.md](docs/MANUAL_TESTING.md) | Roteiro de teste manual, com o que validar no banco, na Stripe e nos logs |
| [docs/postman_collection.json](docs/postman_collection.json) | Coleção do Postman, pronta para importar |

---

## Superfície da API

| Método | Rota | Descrição |
|---|---|---|
| `POST` | `/auth/register` | Cria usuário **e a carteira** (W-01) |
| `POST` | `/auth/token` | Autentica e emite JWT |
| `GET` | `/wallet` | Carteira do usuário atual |
| `POST` | `/wallet/deposit` | Inicia depósito via gateway (202) |
| `POST` | `/wallet/withdraw` | Inicia saque via gateway (202) |
| `POST` | `/wallet/transfer` | Transferência interna (201) |
| `GET` | `/transactions` | Histórico paginado e filtrado (data, tipo, status, faixa de valor) |
| `GET` | `/transactions/{id}` | Detalhe de transação |
| `POST` | `/webhooks/gateway` | Evento do gateway (sem auth, verificação HMAC) |
| `POST` | `/agent/chat` | Pergunta ao agente |
| `GET` | `/agent/sessions/{id}` | Histórico da conversa |

Todos os endpoints exigem JWT, exceto `/auth/*` e o webhook.

---

## Decisões de design

### Gateway: Stripe

Escolhido pela qualidade da documentação e por um detalhe que importa para este desafio: o
esquema de assinatura de webhook da Stripe é público e reproduzível, o que permite testar a
verificação HMAC de ponta a ponta sem tocar na rede. O Mercado Pago seria a escolha melhor para
PIX em produção no Brasil.

A integração usa `httpx` direto em vez do SDK oficial da Stripe — o SDK é síncrono, e bloquear o
event loop dentro de um handler async serializaria a aplicação inteira.

Toda interação passa pelo protocolo `PaymentGateway` ([src/gateway/base.py](src/gateway/base.py)).
Trocar de provedor é adicionar um branch em [src/gateway/factory.py](src/gateway/factory.py) e
nada mais — os testes injetam um `FakeGateway` pelo mesmo contrato.

### O depósito devolve o `client_secret`

`POST /wallet/deposit` retorna o `client_secret` junto com a transação. Sem ele o fluxo seria
inacabável de fora: a API criaria a intenção de pagamento e guardaria justamente o dado que
permite pagá-la.

Com o `client_secret`, o cliente confirma o pagamento usando a **chave publicável** — a chave
secreta nunca sai do servidor, e dados de cartão nunca passam pela nossa API. É o motivo de a
Stripe ter esse mecanismo, e o que mantém a aplicação fora do escopo PCI.

É entrega única: as rotas de listagem e detalhe continuam usando `TransactionResponse` e não
expõem o campo — quem tem o `client_secret` pode confirmar aquele pagamento.

### Camadas: o domínio não conhece HTTP

`router → service → repository`. O service levanta exceções de domínio
(`InsufficientFundsError`, `WalletFrozenError`, …) que não sabem o que é um código HTTP; a
tradução vive num único dicionário em [src/wallet/router.py](src/wallet/router.py). É isso que
permite testar toda a lógica de negócio sem subir framework web nem banco — os 23 testes do
service rodam em meio segundo.

### Atomicidade de saldo e o problema de deadlock

Toda mutação de saldo acontece sob `SELECT ... FOR UPDATE`. Para operações numa carteira só isso
basta, mas **transferência trava duas linhas** — e é aí que mora o problema que a TECHNICAL_SPEC
§4.1 levanta: se Alice→Bob e Bob→Alice rodam ao mesmo tempo, cada uma segura o lock que a outra
precisa, e o PostgreSQL mata uma delas por deadlock.

A solução é adquirir os locks em **ordem global determinística** — sempre pelo menor `wallet.id`,
independentemente de quem é o remetente:

```python
first_id, second_id = sorted([sender.id, recipient.id], key=str)
await self.repo.get_for_update(first_id)
await self.repo.get_for_update(second_id)
```

Assim toda transferência do sistema disputa a mesma linha primeiro e elas enfileiram em vez de
colidir. Há um teste dedicado a essa propriedade
(`test_locks_wallets_in_a_deterministic_order`), que compara a ordem de lock nos dois sentidos.

### Saque é uma saga, não uma transação

O saque debita e **commita a reserva antes** de chamar o gateway, e o lock é liberado nesse
ponto. Duas razões:

1. Segurar o lock durante uma chamada de rede bloquearia toda a carteira pelo tempo que o
   provedor levar para responder.
2. Se o processo morrer no meio do payout, o dinheiro fica *reservado* em vez de gastável duas
   vezes — é o lado seguro para falhar numa carteira.

O preço é precisar de compensação explícita: falha do gateway devolve a reserva e marca a
transação como `FAILED` (S-04), tanto no erro síncrono quanto via webhook `payout.failed`.

### Idempotência de webhook

Duas camadas, porque uma só não basta:

- `gateway_reference` tem constraint `UNIQUE` — o banco impede dois registros para o mesmo
  pagamento.
- A liquidação só age sobre transações em `PENDING`. Um webhook reentregue encontra a transação
  já em estado terminal e não credita de novo.

Além disso a verificação de assinatura valida o **timestamp** dentro de uma janela de 300s. Sem
isso, um payload capturado continuaria válido para sempre — a assinatura sozinha não protege
contra replay.

O endpoint responde `200` para eventos de referência desconhecida e para tipos que não
interessam. Responder erro faria a Stripe reentregar indefinidamente um evento que nunca vamos
reconhecer.

### Schema: Alembic, com paridade garantida contra `create_all`

Migrations versionadas em vez de `Base.metadata.create_all` no startup — versionar o schema junto
com o código é o mínimo para um domínio financeiro.

Isso cria um risco: a produção constrói o schema pela migration e os testes por `create_all`. Se
os dois divergirem, os testes validam um schema que não existe em produção. Por isso o `Base`
carrega uma **naming convention** e as colunas com default têm `server_default` — sem nomes
determinísticos o PostgreSQL nomearia as constraints sozinho e os dois caminhos divergiriam.

A paridade foi verificada renderizando os dois caminhos como DDL e comparando: tabelas,
constraints e índices saem idênticos. O ciclo `downgrade base` → `upgrade head` também foi
exercitado contra um PostgreSQL real.

Quatro ajustes nos modelos vieram dessa conferência, todos para bater com a DDL de referência da
TECHNICAL_SPEC §5:

1. `TIMESTAMPTZ` em vez de `TIMESTAMP` ingênuo
2. Os três índices de `transactions`
3. `server_default` nas colunas com valor padrão
4. `DEFAULT gen_random_uuid()` nas chaves primárias (migration `0002`)

O quarto tem consequência prática: os ids eram gerados só no Python, o que funciona para toda
escrita que passa pelo ORM mas faz um `INSERT` em SQL puro falhar por violação de `NOT NULL` —
seed, migração de dados, script administrativo. A função é nativa do PostgreSQL desde a 13, sem
extensão.

Restam duas diferenças conscientes em relação à DDL: `VARCHAR(n)` no lugar de `TEXT` e
`VARCHAR(3)` no lugar de `CHAR(3)` para a moeda. Vieram do skeleton e não valem uma migration —
no PostgreSQL são o mesmo tipo internamente, `VARCHAR` só acrescenta limite de tamanho, e
`CHAR(3)` seria pior por preencher com espaços à direita.

### Escopo do agente: estrutural, não por confiança no modelo

O requisito A-04 (o agente nunca expõe dados de outro usuário) **não** é implementado pedindo
isso ao modelo no system prompt. As tools são closures sobre `user_id`
([src/agent/tools.py](src/agent/tools.py)):

- `user_id` é variável de fechamento — o LLM não a vê e não pode passá-la.
- Nenhuma tool aceita identificador de usuário ou de carteira como argumento.
- Toda tool resolve a carteira a partir do `user_id` antes de tocar em qualquer transação.

Ou seja: não há nada que uma prompt injection possa sobrescrever. `get_transaction_detail`
consultando o ID de outro usuário retorna exatamente a mesma resposta de um ID inexistente — a
diferença entre as duas confirmaria quais IDs existem.

Os valores monetários atravessam para o LLM como **string**, não float: `float` perderia
centavos.

### Observabilidade: logs estruturados em JSON

Cada mudança de estado de transação emite uma linha JSON com os campos que importam:

```json
{"level":"INFO","logger":"src.wallet.service","event":"deposit.completed",
 "transaction_id":"f330549e-…","transaction_status":"COMPLETED",
 "amount":"250.00","gateway_reference":"pi_3Ty216G…"}
```

Eventos: `deposit.pending`, `deposit.completed`, `deposit.failed`,
`withdrawal.reserved`, `withdrawal.reservation_released`, `withdrawal.completed`,
`transfer.completed`, `webhook.rejected`, `webhook.unknown_reference`.

O formatter em [src/logging_config.py](src/logging_config.py) promove o `extra={...}` da chamada
para campos do objeto JSON. Sem ele o `logging` do Python descarta esses campos — e, pior, sem
handler configurado descarta a linha inteira, já que INFO não passa pelo `lastResort`. Ou seja: o
código emitia os eventos, mas nada saía. O NFR de observabilidade dependia dessa configuração
para existir de fato.

### Resiliência a restart do banco

O engine usa `pool_pre_ping=True`. Sem isso, uma conexão que morreu ociosa — restart do
PostgreSQL, failover, timeout do servidor — continua no pool e é entregue à próxima requisição,
que falha com `connection is closed`. E segue falhando até alguém reiniciar o processo da API.

Foi encontrado na prática: parar e religar o container do banco deixava a API respondendo 500 em
todas as rotas. Com o pre-ping, a conexão morta é testada e substituída silenciosamente.

### Sessões de conversa em memória

`InMemorySessionStore` atende A-05 (multi-turn) e é o que o skeleton entrega. É uma escolha
consciente com limite claro: **o histórico se perde no restart e não funciona com múltiplas
réplicas da API.** Para produção seria Redis ou uma tabela — a interface do store já isola isso,
então é uma troca localizada.

### Provider de LLM trocável

`LLM_PROVIDER` seleciona o adapter em [src/agent/agent.py](src/agent/agent.py); trocar de
Anthropic para OpenAI é mudar a variável de ambiente e descomentar `langchain-openai` no
`pyproject.toml`. Há testes cobrindo cada branch e o erro para provider desconhecido — a troca
precisa ser verificada, não só afirmada.

O modelo padrão é `claude-sonnet-4-6`, que veio na spec e é válido. Como a configuração é por env
var, `LLM_MODEL=claude-sonnet-5` ou `claude-opus-5` funcionam sem tocar em código.

---

## Estratégia de testes

**134 testes, 94% de cobertura.** (Mais 1 pulado: o branch do provider OpenAI, que
depende de `langchain-openai` — dependência opcional, comentada no `pyproject.toml`.)

| Camada | Abordagem |
|---|---|
| Domínio / service | Fakes em memória — sem DB, sem HTTP, sem framework |
| Gateway | `respx` interceptando HTTP; assinaturas HMAC geradas de verdade |
| Tools do agente | Fake repository semeado com **dois usuários**, para provar o escopo |
| API | `AsyncClient` contra o app completo, PostgreSQL real |
| Loop do agente | LLM stubado com script determinístico de tool calls |

Os testes unitários rodam sem infraestrutura por construção: os fixtures de banco ficam em
`tests/integration/conftest.py`, não no conftest raiz.

Dois detalhes que valem menção:

- **`NullPool` no engine de teste.** O pytest-asyncio dá um event loop por teste, e uma conexão
  asyncpg do pool aberta num loop explode quando reutilizada em outro. Não poolar elimina o
  problema.
- **`concurrency = ["greenlet", "thread"]` no coverage.** A ponte async do SQLAlchemy roda em
  greenlets; sem essa configuração o coverage para de rastrear depois do primeiro
  `await session.execute(...)` e reporta o corpo de todo endpoint que toca o banco como código
  morto. Sem a configuração a medição dá 86%; com ela, 94% — e a diferença não é ruído: o
  `auth/router.py` sai de 50% para 92%.

---

## Trade-offs assumidos e o que ficou de fora

- **`passlib` está com `bcrypt` fixado em `<5`.** O `passlib` 1.7.4 (último release de 2020) não
  funciona com `bcrypt` 5.x — um `pip install` limpo produzia um auth que quebrava no primeiro
  hash. Mantive o `passlib` que a spec pede e fixei a versão do bcrypt; a alternativa seria
  abandonar o passlib, que está sem manutenção.
- **Senhas limitadas a 72 bytes.** O bcrypt trunca silenciosamente além disso, o que faria o
  prefixo de 72 bytes autenticar. Rejeitado na validação em vez de truncado.
- **Saque não valida a conta de destino.** O `destination` é gravado como metadado e repassado;
  validar chave PIX ou conta bancária de verdade é escopo de KYC, explicitamente fora do desafio.
- **Mercado Pago não implementado** — a spec pede um gateway. O branch existe no factory e falha
  com mensagem clara.
- **Payout da Stripe em ambiente de teste** exige saldo na conta Stripe; a integração está
  coberta por testes com `respx`, mas uma validação contra a API real depende de conta
  configurada.
- **Sem rate limiting, sem dashboard administrativo, sem conversão de moeda** — fora do escopo
  (BUSINESS_SPEC §10). Transferência entre moedas diferentes é recusada explicitamente em vez de
  tratada como se fosse o mesmo dinheiro.
