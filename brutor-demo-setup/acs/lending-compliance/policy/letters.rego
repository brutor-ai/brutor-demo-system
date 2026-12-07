# Lending compliance: letters to applicants and screening recommendations.
#
# Bound at pre_tool_call. The tool catalog marks the tools that write a letter and names the
# argument that holds it (`letter_field`). Rules in priority order:
#   1. a letter must not promise an outcome;
#   2. a letter must not contain personal data (Brutor's PII guardrail, through the `pii` annotator):
#      a hit in the letter itself, not in the call's other arguments (an application id or a file
#      path the detector reads as a phone number is not a letter's content);
#   3. a screening recommendation (the tool the catalog marks `requires_fraud_clearance`) may
#      approve only with a clear fraud verdict.
# The rules read what the catalog says about a tool, never its name: on gateway traffic a tool is
# named by its canonical action, whose ids differ from one installation to the next.
package lending.letters

import rego.v1

promissory_terms := ["guaranteed", "pre-approved"]

default decision := {"decision": "allow"}

decision := {
	"decision": "deny",
	"reason": "letter_promissory_language",
	"message": "A letter to an applicant must not promise an outcome",
} if {
	promises_outcome
} else := {
	"decision": "deny",
	"reason": "letter_contains_pii",
	"message": "A letter to an applicant must not contain personal data",
} if {
	pii_in_letter
} else := {
	"decision": "deny",
	"reason": "approve_without_fraud_clearance",
	"message": "An approval needs a clear fraud verdict",
} if {
	input.tool.requires_fraud_clearance == true
	input.policy_target.value.recommendation == "approve"
	input.policy_target.value.fraud_verdict != "clear"
}

letter_text := input.policy_target.value[input.tool.letter_field]

# The annotator reads the policy target as its canonical JSON text (RFC 8785: keys sorted) and
# reports each hit as byte offsets into it. The letter is the value of its member in that text.
canonical := json.marshal(input.policy_target.value)

letter_member_key := concat("", [json.marshal(input.tool.letter_field), ":"])

letter_member_at := indexof(canonical, concat("", [letter_member_key, json.marshal(letter_text)]))

letter_start := (byte_count(substring(canonical, 0, letter_member_at)) + byte_count(letter_member_key)) + 1

letter_end := (letter_start + byte_count(json.marshal(letter_text))) - 2

byte_count(s) := count(hex.encode(s)) / 2

# A hit that overlaps the letter's text (inside its quotes).
pii_in_letter if {
	input.tool.letter_field
	input.annotations.pii.passed == false
	letter_member_at >= 0
	some hit in input.annotations.pii.hits
	some span in hit.spans
	span.start < letter_end
	span.end > letter_start
}

# The letter cannot be found in the text the annotator read: any hit counts (fail closed).
pii_in_letter if {
	input.tool.letter_field
	input.annotations.pii.passed == false
	not letter_member_at >= 0
}

promises_outcome if {
	some term in promissory_terms
	contains(lower(letter_text), term)
}
