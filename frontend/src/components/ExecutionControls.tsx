import type { ComponentProps } from "react";
import { EXECUTION_UNAVAILABLE_REASON } from "../lib/aircraft";
import { Button, Notice } from "./ui";

type ExecutionButtonProps = Omit<ComponentProps<typeof Button>, "onClick" | "disabled" | "disabledReason">;

/** A consequential action control that cannot issue a request in this phase. */
export function ExecutionButton(props: ExecutionButtonProps) {
  return <Button {...props} disabled disabledReason={EXECUTION_UNAVAILABLE_REASON} title={EXECUTION_UNAVAILABLE_REASON} />;
}

/** Visible explanation placed beside each group of unavailable actions. */
export function ExecutionUnavailableNotice() {
  return (
    <div role="status" aria-live="polite" aria-atomic="true">
      <Notice tone="warn" title="Aircraft execution unavailable">
        Backend execution authorization has not been implemented. Mission approval and operator role do not authorize aircraft actions.
      </Notice>
    </div>
  );
}
