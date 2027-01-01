# Purchasing message templates

Outbound messages for the Purchasing screen (purchasing_quotes_spec.md section 8).
Each template starts at a `## name` heading and runs to the next one. They are
Jinja2: `{{ name }}` is filled in when the message is made. Edit the wording freely;
keep the heading names.

Variables: `vendor` (name, phone, ...), `order` (id, item_name, quantity, ...),
`quote` (price, currency, unit, ...), `item` (item, strength and form), `qty`,
`price`, `currency`, `unit` ("per box of 100", or empty), `delivery` (the order's
delivery address, or the address in ALBERT_DELIVERY / ALBERT_LOCATION),
`owner` (the name in ALBERT_USER_NAME, or "the buyer"), `location` (ALBERT_LOCATION).

## payment_request
Hello {{ vendor.name }}, this is {{ owner }}{% if location %} in {{ location }}{% endif %} regarding order #{{ order.id }}:
{{ item }} × {{ qty }} at {{ price }} {{ currency }} {{ unit }}. I'd like to proceed.
Please send your accepted payment methods (bank transfer, Wise, PayPal, etc.)
and the account details needed, plus shipping cost and estimated delivery time
to {{ delivery }}. Thank you.
