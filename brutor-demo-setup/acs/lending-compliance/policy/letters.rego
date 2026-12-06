# Lending compliance: letters to applicants and screening recommendations.
#
# Bound at pre_tool_call. The tool catalog marks the tools that write a letter and names the
# argument that holds it (`letter_field`). Rules in priority order:
#   1. a letter must not promise an outcome;
#   2. a letter must not contain personal data (Brutor's PII guardrail, through the `pii` annotator);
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
	input.tool.letter_field
	input.annotations.pii.passed == false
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

promises_outcome if {
	some term in promissory_terms
	contains(lower(letter_text), term)
}
