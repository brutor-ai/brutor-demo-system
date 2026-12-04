// Lending compliance: a decline letter names its reason code.
// The Cedar request is the ACS fixed mapping: principal Agent::"<verified agent id>",
// action Action::"<point>", resource Tool::"<tool>", context = the snapshot + annotations.

@id("baseline")
permit (principal, action, resource);

@id("decline_letter_missing_reason_code")
forbid (
  principal,
  action == Action::"pre_tool_call",
  resource == Tool::"write_file"
)
when {
  context has tool_call &&
  context.tool_call has args &&
  context.tool_call.args has kind &&
  context.tool_call.args.kind == "decline" &&
  !(context.tool_call.args has reason_code)
};
