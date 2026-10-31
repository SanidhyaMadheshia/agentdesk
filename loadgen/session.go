package main

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"strings"
)

type message struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

// tools go out with every request, so their schemas are part of the shared prompt prefix, as in a real agent.
var tools = json.RawMessage(`[
 {"type":"function","function":{"name":"lookup_order","description":"Look up an order's status, items and delivery date by order id","parameters":{"type":"object","properties":{"order_id":{"type":"string"}},"required":["order_id"]}}},
 {"type":"function","function":{"name":"track_shipment","description":"Get carrier tracking events for an order","parameters":{"type":"object","properties":{"order_id":{"type":"string"}},"required":["order_id"]}}},
 {"type":"function","function":{"name":"issue_refund","description":"Refund all or part of an order. Requires policy eligibility","parameters":{"type":"object","properties":{"order_id":{"type":"string"},"amount":{"type":"number"},"reason":{"type":"string"}},"required":["order_id","amount","reason"]}}},
 {"type":"function","function":{"name":"cancel_order","description":"Cancel an order that has not shipped","parameters":{"type":"object","properties":{"order_id":{"type":"string"}},"required":["order_id"]}}}
]`)

var toolNames = []string{"lookup_order", "track_shipment", "issue_refund", "cancel_order"}

var statuses = []string{"processing", "shipped", "in_transit", "delayed", "delivered"}

var policyLines = []string{
	"Refunds are allowed within 30 days of delivery if the item is unused and in original packaging.",
	"Orders that have not shipped can be cancelled for a full refund without manager approval.",
	"Refunds above 200 USD require human approval before they are issued.",
	"Never promise a delivery date; quote the carrier estimate and say it may change.",
	"Verify the order id with the customer before taking any action on the order.",
	"If a shipment is more than 7 days late, offer a 10 percent store credit once per order.",
	"Damaged items are refunded in full; ask the customer for a photo first.",
	"Do not share other customers' data or internal notes under any circumstances.",
	"Escalate to a human if the customer asks for a manager or mentions legal action.",
	"Keep answers short, polite and specific. Use the tools instead of guessing order data.",
	"Digital goods are non-refundable after download unless the file is defective.",
	"Shipping fees are refunded only when the order is cancelled before shipping or arrives damaged.",
}

// systemPrompt is identical for every session, so it is the prefix the cache can share (~1.5k tokens).
var systemPrompt = buildSystemPrompt(6000)

func buildSystemPrompt(minChars int) string {
	var b strings.Builder
	b.WriteString("You are the ShopCo customer support agent. Follow this policy exactly.\n\n")
	for i := 0; b.Len() < minChars; i++ {
		fmt.Fprintf(&b, "%d. %s\n", i+1, policyLines[i%len(policyLines)])
	}
	return b.String()
}

// session is one simulated customer: an opening message, then one tool result per turn.
type session struct {
	id    int
	turns int
	order string
	rng   *rand.Rand
}

// newSession is deterministic for a given seed and id, so runs are reproducible.
func newSession(id int, seed uint64, minTurns, maxTurns int) *session {
	rng := rand.New(rand.NewPCG(seed, uint64(id)))
	return &session{
		id:    id,
		turns: minTurns + rng.IntN(maxTurns-minTurns+1),
		order: fmt.Sprintf("A%05d", rng.IntN(100000)),
		rng:   rng,
	}
}

// userTurn returns the message sent before the model's turn-th reply.
// shortcut: tool results are sent as user messages with tool_choice=none, so we don't parse streamed
// tool_calls; the harness (phase 2) sends real tool messages.
func (s *session) userTurn(turn int) message {
	if turn == 0 {
		return message{"user", fmt.Sprintf("Hi, my order %s hasn't arrived yet. Can you check it?", s.order)}
	}
	result, _ := json.Marshal(map[string]any{
		"order_id":  s.order,
		"status":    statuses[s.rng.IntN(len(statuses))],
		"days_late": s.rng.IntN(10),
		"amount":    10 + s.rng.IntN(490),
	})
	return message{"user", fmt.Sprintf("Tool %s returned: %s\nContinue helping the customer.", toolNames[turn%len(toolNames)], result)}
}
