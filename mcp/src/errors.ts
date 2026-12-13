export class ToolError extends Error {}

export const errors = {
  input: "Invalid input.",
  invalidSpec: "InvalidSpec",
  budget: "BudgetTooSmall",
  zeroMin: "ZeroMinOut",
  duplicate: "DuplicateLegToken",
  rpc: "RPC read failed.",
  unknown: "RPC response is unknown.",
  chain: "Expected Elysium chain 99901.",
  deployment: "Deployment is not configured.",
  deploymentInvalid: "Deployment configuration is invalid.",
  code: "Deployment code is missing or does not match.",
  source: "Route data source is not configured.",
  routeData: "Route data could not be read.",
  route: "Route not found.",
  ticket: "Cancel ticket does not match the order.",
  writeTicket: "Cancel ticket file could not be created.",
  ended: "Order has already ended.",
} as const;

export function fail(message: string): never {
  throw new ToolError(message);
}
