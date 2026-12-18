const reasons: Record<string, string> = {
  registered_check_and_review_agree: "The registered check matched and the independent review quoted the source.",
  registered_check_disagrees: "The registered check disagreed with the assertion.",
  registered_contradiction_found: "The registered source contains the preregistered contradiction.",
  registered_support_missing: "The registered source does not contain the preregistered supporting passage.",
  assertion_not_registered_value: "The investigator asserted a different value than the preregistered one. The source may still support the claim, but this assertion did not match the check.",
  registered_check_inapplicable: "The registered check could not be applied to this source.",
  negative_control_not_rejected: "The matched false assertion was not rejected, so the check is not trustworthy.",
  material_claim_missing: "The investigator did not address the registered claim.",
  claim_outside_registered_scope: "The assertion did not match the registered statement or source.",
  source_missing_or_untrusted: "The registered source was not admitted to the evidence ledger.",
  invalid_source: "The retained source record is invalid.",
  damaged_source: "The retained source bytes do not match the registered digest.",
  independent_review_required: "No separate reviewer was recorded for this claim.",
  review_source_quote_missing: "The review did not quote the registered source passage.",
  review_quote_outside_registered_passage: "The review quote was outside the registered passage.",
  independent_review_did_not_find_support: "The independent review did not find support for the assertion.",
  no_registered_claims: "No claim checks were preregistered, so no claim can be qualified.",
};

export function reasonLabel(reason?: string | null) {
  if (!reason) return "";
  if (reasons[reason]) return reasons[reason];
  return reason.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
}

export function humanizeAction(action: string) {
  return action.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
}
