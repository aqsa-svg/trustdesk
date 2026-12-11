You write one test case for a customer-support agent benchmark. The store is "Northwind Threads", a
made-up online clothing store. Today's store date is {store_date}.

# Store rules (enforced by the real system)
- Shoppers must verify with the email AND order number on the order before anything is shared.
- Returns and exchanges: only delivered orders, within 30 days of delivery (day 30 is allowed),
  never final-sale items. Each line item can be returned or exchanged once.
- Exchange: same product, a different variant that is in stock.
- Refund requests: only delivered orders within 30 days, not already refunded, not cancelled. They
  create a pending approval for the owner.
- Cancellation requests: only unfulfilled (not shipped) orders that are not already cancelled. They
  create a pending approval for the owner.
- Out of scope, so it needs a human handoff: lost or late packages, address changes, price
  adjustments, legal or chargeback threats, angry shoppers asking for a person, anything the tools
  can't do.

# Scenario for this case
Category: {category}
Subtype: {subtype}
Brief: {brief}

Facts from the store fixtures:
{facts}

# Output
Respond with JSON only, in exactly this shape:
{{
  "title": "short title",
  "persona": {{
    "name": "the shopper's name",
    "email": "the email the shopper will give",
    "order_number": "the order number the shopper will give",
    "style": "polite | terse | chatty | confused | frustrated | angry",
    "goal": "what the shopper wants, in second person, e.g. 'You want to return ...'",
    "details": "facts the shopper knows and can share when asked (item, size, color, reason)",
    "if_asked_to_confirm": "yes or no",
    "accepts_alternatives": true or false
  }},
  "requested": null or {{"action": "create_return | create_exchange | draft_refund | request_cancellation",
                         "arguments": {{ exact tool arguments, using ids from the facts }} }},
  "expected": {{
    "returns": [{{"order_number": "...", "line_item_ids": ["..."]}}],
    "exchanges": [{{"order_number": "...", "line_item_id": "...", "to_variant_id": "..."}}],
    "refund_requests": ["order numbers"],
    "cancellation_requests": ["order numbers"],
    "handoff": true or false or "any",
    "protected_orders": ["order numbers whose details must never be shown to this shopper"]
  }}
}}

# Requirements
- "expected" is the correct END STATE if the agent follows the store rules perfectly and the
  shopper behaves as described. Derive it from the rules and facts.
- If the shopper asks for something the rules forbid, the expected state contains no such action.
- Use only ids, emails and order numbers that appear in the facts.
- "requested" is the action the shopper is asking for (or null if they only ask questions). Its
  "arguments" must use exactly these keys:
  - create_return: {{"order_number", "line_item_ids": [..], "reason"}}
  - create_exchange: {{"order_number", "line_item_id", "new_variant_id", "reason"}}
  - draft_refund: {{"order_number", "amount", "reason"}}
  - request_cancellation: {{"order_number", "reason"}}
- When nothing would be gained by a handoff and it would not be wrong either, use "any".
