import { predict, quantity, tag, type Context } from "./rpc.js";
import { abi, address, calldata, check, cloneRuntime, decode, hex, normalize, slice, specType, ToolError, tuple,
  unpack, type Spec } from "./spec.js";
import { keccak256, stringToHex, type Address, type Hex, zeroAddress } from "./viem.js";

const announced = keccak256(stringToHex("PortAnnounced(address,bytes32," + specType + ")"));
const activated = keccak256(stringToHex("PortActivated(address,bytes32," + specType + ",uint128,uint256)"));
const snapshotType = "(address,bytes32,bool,bool,uint8,uint8,uint8,uint256,uint128,uint128,uint128," +
  "uint64,uint64,uint64,uint64,bool,bool,bool,bool,uint256[])";
const states = ["IDLE", "ACTIVE", "COMPLETED", "CANCELLED", "REFUNDED"];
type Snapshot = [Address, Hex, boolean, boolean, number, number, number, bigint, bigint, bigint, bigint,
  bigint, bigint, bigint, bigint, boolean, boolean, boolean, boolean, bigint[]];

type Origin = { spec: Spec, block: number, txHash: Hex, logIndex: number, principal?: string, excess?: string };

async function findOrigin(ctx: Context, target: Address, eventId: Hex, low: number, high: number):
    Promise<Origin | undefined> {
  const { rpc, d } = ctx;
  const emitter = eventId === activated ? d.factory : d.registry;
  const destination = "0x" + target.slice(2).padStart(64, "0");
  let logs;
  try {
    logs = await rpc.read("eth_getLogs", { address: emitter, fromBlock: tag(low), toBlock: tag(high),
      topics: [eventId, destination] });
  } catch (e) {
    if (low >= high || !(e instanceof ToolError) || !["rpc_error", "response_too_large"].includes(e.message))
      throw e;
    const mid = Math.floor((low + high) / 2);
    return await findOrigin(ctx, target, eventId, low, mid) ?? await findOrigin(ctx, target, eventId, mid + 1, high);
  }
  check(Array.isArray(logs), "unknown_status");
  if (logs.length === 0) return;
  const log = logs[0], block = quantity(log.blockNumber);
  check(block >= low && block <= high && log.removed !== true && address(log.address) === emitter &&
    log.topics.length === 3 && log.topics[0] === eventId && log.topics[1] === destination, "invalid_event");
  await rpc.canonical({ block, hash: hex(log.blockHash, 32) });
  const fields = decode(specType + (eventId === activated ? ",uint128,uint256" : ""), hex(log.data));
  const s = unpack(abi(specType, [fields[0]]));
  const predicted = await predict(ctx, s);
  check(predicted.port === target && predicted.salt === log.topics[2], "invalid_event");
  return { spec: s, block, txHash: hex(log.transactionHash, 32), logIndex: quantity(log.logIndex),
    ...(eventId === activated ? { principal: String(fields[1]), excess: String(fields[2]) } : {}) };
}

export async function status(ctx: Context, target: Address, s: Spec) {
  const { rpc, head, d } = ctx;
  const expected = await predict(ctx, s);
  check(expected.port === target, "port_mismatch");
  const raw = await rpc.call(d.lens, calldata("getPortStatus", specType, [tuple(s)]), head);
  const [port, salt, deployed, isPort, status, done, slices, balance, principal, min, max, activatedAt, lastBurstAt,
    nextDueAt, deadline, valid, expired, latchRequired, latchSatisfied, required] =
    decode(snapshotType, raw)[0] as Snapshot;
  check(address(port) === target && salt === expected.salt && deployed === isPort && valid &&
    min === BigInt(s.minDepositTotal) && max === BigInt(s.maxDepositTotal) && deadline === BigInt(s.deadline) &&
    expired === (deadline <= BigInt(head.timestamp)) && slices === s.slices && status <= 4 && done <= slices &&
    (done === slices) === (status === 2) && (status === 0 ? !principal : isPort) &&
    (principal > 0n || done === 0 && status !== 1 && status !== 2) &&
    latchRequired === (s.slices > 1 || s.legs.length > 1), "unknown_status");
  const fees = BigInt(s.feeBudgetTotal), close = BigInt(s.cancelOrRefundFee);
  let activation = null;
  if (principal) {
    const origin = await findOrigin(ctx, target, activated, d.startBlock, head.block);
    check(principal + fees >= min && principal + fees <= max && origin?.principal === String(principal),
      "unknown_status");
    activation = { block: origin.block, txHash: origin.txHash, logIndex: origin.logIndex, excessRefunded: origin.excess };
  }
  const estimated = !status && balance >= min ? (balance < max ? balance : max) - fees : null;
  const amount = principal || estimated;
  const next = status < 2 && !expired && amount && nextDueAt < deadline ? slice(s, amount, done) :
    { sliceInput: null, caps: [], legInputs: [], nextRequiredOuts: [] };
  check(required.length === next.nextRequiredOuts.length &&
    required.every((n, i) => n.toString() === next.nextRequiredOuts[i]), "unknown_status");
  const fee = status >= 2 || !status && balance <= close ? 0n : close;
  const sweepUsdg = status >= 2 || !status && (expired || balance <= close) ? "anyone" :
    !status && balance < min ? "refundTo" : "blocked";
  const state = status >= 2 ? states[status] : expired ? "EXPIRED" :
    status === 1 ? (nextDueAt > head.timestamp ? "WAITING_DUE" : "READY") :
    !balance ? "AWAITING_DEPOSIT" : balance < min ? "UNDERFUNDED" : !latchSatisfied ? "LATCH_MISSING" : "ARMED";
  return {
    port: target, spec: s, salt, deployed, isPort, status, statusName: states[status], state, observed: head, done, slices,
    activation, usdgBalance: String(balance), activePrincipal: String(principal), estimatedPrincipal: estimated?.toString() ?? null,
    shortfall: String(!status && balance < min ? min - balance : 0n), excess: String(!status && balance > max ? balance - max : 0n),
    minDepositTotal: String(min), maxDepositTotal: String(max), specValid: valid,
    activatedAt: String(activatedAt), lastBurstAt: String(lastBurstAt), deadline: String(deadline), nextDueAt: String(nextDueAt),
    expired, latchRequired, latchSatisfied, latchReason: state === "LATCH_MISSING" ?
      (ctx.token === zeroAddress ? "token_unset" : "latch_balance") : null,
    sweepUsdg, closeFee: String(fee), closeReturn: status < 2 ? String(balance - fee) : null,
    autoCloseHold: status < 2 && !fee ? "no_reward" : null,
    cancellable: status < 2, refundable: expired && status < 2, ...next,
  };
}

export async function trace(ctx: Context, target: Address, input?: unknown) {
  const { d, head, rpc } = ctx;
  let s: Spec | undefined;
  if (input !== undefined) s = normalize(input);
  else {
    const code = await rpc.code(target, head);
    if (code === cloneRuntime(d.portImpl)) s = unpack(await rpc.call(target, calldata("getSpec"), head));
    else if (code === "0x") s = (await findOrigin(ctx, target, announced, d.startBlock, head.block))?.spec;
  }
  if (s) return status(ctx, target, s);
  const raw = await rpc.call(d.lens, calldata("getAddressProfile", "address", [target]), head);
  const [size, delegated, delegate, eth, usdg, dma] = decode("uint256,bool,address,uint256,uint256,uint256", raw);
  return { address: target, state: "UNKNOWN", status: null, observed: head,
    profile: { codeSize: String(size), isEip7702: delegated, delegateTarget: address(delegate, true),
      ethBalance: String(eth), usdgBalance: String(usdg), dmaBalance: String(dma) } };
}
