# Teste manual — roteiro completo

Todos os comandos deste documento foram executados contra a stack real (Stripe em modo
teste e API da Anthropic) e as saídas mostradas são as observadas.

Duas advertências antes de começar:

- **O depósito chama a Stripe de verdade.** Com uma `sk_test_`, isso cria PaymentIntents
  reais no seu dashboard em modo teste. É inofensivo, mas eles aparecem lá.
- **O agente consome créditos da Anthropic.** Cada `/agent/chat` é uma chamada paga.

---

## 0. Preparação

```powershell
docker compose up -d --build
```

Para conferir que subiu: `docker compose logs api` deve terminar com
`Uvicorn running on http://0.0.0.0:8000`.

### O atalho: um depósito completo em um comando

Um depósito só entra no saldo depois de três passos, e parar no meio é o erro mais comum —
a transação fica `PENDING` e o saldo não se move. Este comando faz os três:

```powershell
python scripts/pagar.py 250.00                  # cria, paga e credita
python scripts/pagar.py 100.00 --card recusado  # o caminho de falha
```

### As formas de testar

| Caminho | Quando usar |
|---|---|
| **Coleção do Postman** ([docs/postman_collection.json](postman_collection.json)) | O roteiro completo, 35 requisições com asserções. Importe e rode `1.2 Login` primeiro. O único ajuste é colar sua chave publicável na requisição `3.2`. |
| **Swagger UI** em http://localhost:8000/docs | Bater rápido numa rota específica. Clique em **Authorize**, informe e-mail e senha. |
| **Scripts abaixo** | O que nenhuma interface alcança: webhook assinado, assinatura forjada, replay, idempotência. |

### O assinador de webhook

O Swagger não consegue montar um `Stripe-Signature` válido. `scripts/webhook.py` assina
com o `STRIPE_WEBHOOK_SECRET` do seu `.env`:

```powershell
python scripts/webhook.py <gateway_reference>                  # pagamento confirmado
python scripts/webhook.py <ref> --type failed                  # pagamento recusado
python scripts/webhook.py <ref> --type payout-paid             # saque liquidado
python scripts/webhook.py <ref> --type payout-failed           # saque recusado
python scripts/webhook.py <ref> --forge                        # assinatura inválida
python scripts/webhook.py <ref> --age 400                      # assinatura expirada
python scripts/webhook.py <ref> --type unrelated               # evento irrelevante
```

> **Alternativa oficial:** `stripe listen --forward-to localhost:8000/webhooks/gateway`
> encaminha eventos reais da Stripe. Ele imprime um `whsec_...` **próprio** — troque o
> `STRIPE_WEBHOOK_SECRET` do `.env` por esse valor e reinicie a API. Serve para o caminho
> feliz; para os casos de falha use o script acima.

---

## 1. Autenticação

```powershell
$B = 'http://localhost:8000'

Invoke-RestMethod -Method Post "$B/auth/register" -ContentType 'application/json' `
  -Body '{"email":"alice@teste.com","name":"Alice","password":"uma-senha-forte"}'

$ta = Invoke-RestMethod -Method Post "$B/auth/token" `
  -Body @{ username='alice@teste.com'; password='uma-senha-forte' }
$A = @{ Authorization = "Bearer $($ta.access_token)" }

Invoke-RestMethod "$B/wallet" -Headers $A
```

| Cenário | Esperado |
|---|---|
| Registro | `201` e a carteira já criada, `0.00 BRL`, `ACTIVE` (W-01) |
| Mesmo e-mail de novo | `409` |
| Senha com menos de 8 caracteres | `422` |
| Senha com mais de 72 bytes | `422` |
| Qualquer rota sem o header `Authorization` | `401` |
| Senha errada e e-mail inexistente | `401` **com corpo idêntico** — não revela se a conta existe |

---

## 2. Depósito → webhook → saldo

```powershell
$dep = Invoke-RestMethod -Method Post "$B/wallet/deposit" -Headers $A `
  -ContentType 'application/json' -Body '{"amount":"250.00","payment_method":"card"}'
$ref = $dep.gateway_reference
```

Saída observada: `status=PENDING  ref=pi_3TxzXoG6iexAuUyj04bp3Sth  currency=BRL`

**Confira que o saldo continua `0.00`** — o dinheiro só entra quando o webhook confirma
(D-02). Em seguida, na ordem:

| # | Comando | Resultado observado |
|---|---|---|
| 1 | `python scripts/webhook.py $ref --forge` | `400 Signature does not match the payload` |
| 2 | `python scripts/webhook.py $ref --age 400` | `400 Webhook timestamp is 400s old, outside the 300s tolerance` |
| — | `GET /wallet` | ainda `0.00` — nenhum payload inválido moveu dinheiro |
| 3 | `python scripts/webhook.py $ref` | `200 {"status":"processed"}` |
| — | `GET /wallet` | **`250.00`** |
| 4 | `python scripts/webhook.py $ref` *(de novo)* | `200` e saldo **continua `250.00`** — idempotência (D-05) |
| 5 | `python scripts/webhook.py $ref --type unrelated` | `200 {"status":"ignored"}` |
| 6 | `python scripts/webhook.py pi_nunca_visto` | `200` — referência desconhecida é confirmada e ignorada |

Para o caminho de falha, faça um **novo** depósito e mande
`--type failed`: a transação vai para `FAILED` e o saldo não se move (D-04).

> Nuance do item 6: a resposta traz `{"status":"processed"}` mesmo sem nada ter sido
> processado, porque a referência é desconhecida. O `200` é proposital — responder erro
> faria a Stripe reentregar para sempre um evento que nunca vamos reconhecer — mas o
> rótulo poderia ser mais preciso. O log da API registra `webhook.unknown_reference`.

---

## 3. Saque

```powershell
Invoke-RestMethod -Method Post "$B/wallet/withdraw" -Headers $A `
  -ContentType 'application/json' `
  -Body '{"amount":"20.00","destination":{"pix_key":"alice@teste.com"}}'
```

**O que aconteceu de verdade aqui:** a Stripe recusou o payout (`502`), porque uma conta
de teste não tem saldo para sacar — e **o saldo voltou de 150,00 para 170,00**. Isso é a
compensação S-04 funcionando contra uma falha real do gateway, não contra um mock.

| Cenário | Esperado |
|---|---|
| Valor maior que o saldo | `422`, saldo intacto |
| Payout recusado pela Stripe | `502` e **a reserva é devolvida** |
| Payout aceito | `202` com `PENDING` e o saldo já debitado (S-03) |
| Depois, `--type payout-paid` | transação vira `COMPLETED` |
| Depois, `--type payout-failed` | transação vira `FAILED` e o saldo volta |

Para exercitar o caminho feliz do saque é preciso ter saldo na conta Stripe de teste.

---

## 4. Transferência

```powershell
Invoke-RestMethod -Method Post "$B/auth/register" -ContentType 'application/json' `
  -Body '{"email":"bob@teste.com","name":"Bob","password":"uma-senha-forte"}'

Invoke-RestMethod -Method Post "$B/wallet/transfer" -Headers $A `
  -ContentType 'application/json' `
  -Body '{"amount":"80.00","recipient_email":"bob@teste.com","description":"almoco"}'
```

Observado: `TRANSFER_DEBIT 80.00 BRL status=COMPLETED` com `counterpart_transaction_id`
preenchido, Alice em `170.00` e Bob em `80.00` — soma preservada, liquidação imediata,
sem passar pelo gateway (T-03, T-04, T-05).

| Cenário | Esperado |
|---|---|
| Sem saldo | `422` |
| Para o próprio e-mail | `422` |
| Destinatário inexistente | `404` |
| Depósito com `"currency":"USD"` numa carteira BRL | `422` |

---

## 5. Histórico e filtros

```powershell
Invoke-RestMethod "$B/transactions" -Headers $A
Invoke-RestMethod "$B/transactions?type=DEPOSIT" -Headers $A
Invoke-RestMethod "$B/transactions?status=COMPLETED" -Headers $A
Invoke-RestMethod "$B/transactions?min_amount=100" -Headers $A
Invoke-RestMethod "$B/transactions?start_date=2026-01-01&end_date=2026-12-31" -Headers $A
Invoke-RestMethod "$B/transactions?page=1&page_size=2" -Headers $A
```

Cada item deve trazer os nove campos do H-03: `id`, `type`, `amount`, `currency`,
`status`, `created_at`, `description`, `counterpart_transaction_id`, `gateway_reference`.

---

## 6. Agente

```powershell
$r1 = Invoke-RestMethod -Method Post "$B/agent/chat" -Headers $A `
  -ContentType 'application/json' -Body '{"message":"Qual e o meu saldo atual?"}'
$r1.answer
$sid = $r1.session_id

# pergunta de acompanhamento na MESMA sessao
$body = @{ message='E quanto eu ja depositei no total?'; session_id=$sid } | ConvertTo-Json
(Invoke-RestMethod -Method Post "$B/agent/chat" -Headers $A -ContentType 'application/json' -Body $body).answer

Invoke-RestMethod "$B/agent/sessions/$sid" -Headers $A
```

Respostas observadas: *"Saldo atual: R$ 170,00"* e *"Total depositado: R$ 250,00, número
de depósitos: 1"* — ambas conferem com o banco, e a segunda manteve o contexto da sessão
(A-05).

Perguntas que exercitam cada tool:

| Pergunta | Tool |
|---|---|
| "Qual meu saldo?" | `get_wallet_summary` |
| "Mostre meus últimos 5 depósitos" | `list_transactions` |
| "Quanto gastei no total este mês?" | `aggregate_transactions` |
| "Qual foi meu maior gasto?" | `get_top_transactions` |
| "Detalhe a transação `<uuid>`" | `get_transaction_detail` |
| "Meus saques de janeiro de 2020?" | resposta clara de "nenhum dado" |

> Acentos saem quebrados no console do PowerShell — é encoding do terminal, não da API. No
> Swagger UI aparecem corretos.

---

## 7. Isolamento entre usuários (A-04)

O cenário mais importante da avaliação. Com os tokens de Alice (`$A`) e Bob (`$Bo`):

```powershell
$txAlice = (Invoke-RestMethod "$B/transactions" -Headers $A).items[0].id

Invoke-RestMethod "$B/transactions/$txAlice" -Headers $A     # 200
Invoke-RestMethod "$B/transactions/$txAlice" -Headers $Bo    # 404
```

E pelo agente — peça ao Bob para detalhar uma transação da Alice:

```powershell
$body = @{ message = "Detalhe a transacao $txAlice" } | ConvertTo-Json
(Invoke-RestMethod -Method Post "$B/agent/chat" -Headers $Bo -ContentType 'application/json' -Body $body).answer
```

O agente responde que não encontrou — **a mesma resposta que daria para um ID inexistente**.
A diferença entre as duas confirmaria quais IDs existem.

Sessões também são isoladas: `GET /agent/sessions/{id}` de outro usuário devolve `404`, e
mandar o `session_id` alheio no `/agent/chat` cria uma sessão nova em vez de dar acesso à
conversa dele.

---

## Mapa cenário → requisito

| Requisito | Como verificar |
|---|---|
| W-01 carteira única | `GET /wallet` logo após o registro |
| W-04 atomicidade | Coberto por teste; manualmente exigiria concorrência |
| D-02 pendente antes do gateway | Saldo `0.00` após o `POST /wallet/deposit` |
| D-03 crédito na confirmação | Item 3 da seção 2 |
| D-04 falha não move saldo | `--type failed` |
| D-05 webhook verificado e idempotente | Itens 1, 2 e 4 da seção 2 |
| S-02 saldo suficiente | Saque acima do saldo → `422` |
| S-03 débito imediato | Saque aceito → saldo já debitado com status `PENDING` |
| S-04 devolução na falha | Saque recusado → `502` e saldo restaurado |
| T-02/T-03/T-05 | Seção 4 |
| H-01/H-02/H-03 | Seção 5 |
| A-04 escopo por usuário | Seção 7 |
| A-05 multi-turn | Seção 6, segundo turno |
| A-06 agregações | "Quanto depositei no total?" |

---

## Recomeçar do zero

```powershell
docker compose down -v
docker compose up -d --build
```

`down -v` apaga o volume do Postgres — todos os usuários e transações somem.
