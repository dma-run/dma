// keccak256 + minimal ABI encoding + CREATE2, computed in the page (no libraries).
const DmaV2 = (() => {
  const RC = [1n,0x8082n,0x800000000000808an,0x8000000080008000n,0x808bn,0x80000001n,0x8000000080008081n,0x8000000000008009n,0x8an,0x88n,0x80008009n,0x8000000an,0x8000808bn,0x800000000000008bn,0x8000000000008089n,0x8000000000008003n,0x8000000000008002n,0x8000000000000080n,0x800an,0x800000008000000an,0x8000000080008081n,0x8000000000008080n,0x80000001n,0x8000000080008008n];
  const ROT = [0,1,62,28,27,36,44,6,55,20,3,10,43,25,39,41,45,15,21,8,18,2,61,56,14];
  const PI = [0,10,20,5,15,16,1,11,21,6,7,17,2,12,22,23,8,18,3,13,14,24,9,19,4];
  // 32-bit lane halves for speed
  const rc = RC.map(v => [Number(v & 0xffffffffn), Number(v >> 32n)]);
  function f(s) { // s: Uint32Array(50), lane i = [lo=s[2i], hi=s[2i+1]]
    const C = new Uint32Array(10), B = new Uint32Array(50);
    for (let r = 0; r < 24; r++) {
      for (let x = 0; x < 5; x++) { C[2*x] = s[2*x]^s[2*x+10]^s[2*x+20]^s[2*x+30]^s[2*x+40]; C[2*x+1] = s[2*x+1]^s[2*x+11]^s[2*x+21]^s[2*x+31]^s[2*x+41]; }
      for (let x = 0; x < 5; x++) {
        const a = (x+4)%5, b = (x+1)%5, lo = C[2*b], hi = C[2*b+1];
        const dlo = C[2*a] ^ ((lo << 1) | (hi >>> 31)), dhi = C[2*a+1] ^ ((hi << 1) | (lo >>> 31));
        for (let y = 0; y < 25; y += 5) { s[2*(x+y)] ^= dlo; s[2*(x+y)+1] ^= dhi; }
      }
      for (let i = 0; i < 25; i++) {
        const n = ROT[i], lo = s[2*i], hi = s[2*i+1]; let rlo, rhi;
        if (n === 0) { rlo = lo; rhi = hi; } else if (n < 32) { rlo = (lo << n) | (hi >>> (32-n)); rhi = (hi << n) | (lo >>> (32-n)); }
        else if (n === 32) { rlo = hi; rhi = lo; } else { const m = n-32; rlo = (hi << m) | (lo >>> (32-m)); rhi = (lo << m) | (hi >>> (32-m)); }
        B[2*PI[i]] = rlo; B[2*PI[i]+1] = rhi;
      }
      for (let y = 0; y < 25; y += 5) for (let x = 0; x < 5; x++) {
        const i = x+y, j = (x+1)%5+y, k = (x+2)%5+y;
        s[2*i] = B[2*i] ^ (~B[2*j] & B[2*k]); s[2*i+1] = B[2*i+1] ^ (~B[2*j+1] & B[2*k+1]);
      }
      s[0] ^= rc[r][0]; s[1] ^= rc[r][1];
    }
  }
  function keccak(bytes) { // Uint8Array -> Uint8Array(32)
    const rate = 136, s = new Uint32Array(50), q = new Uint8Array(Math.ceil((bytes.length+1)/rate)*rate);
    q.set(bytes); q[bytes.length] ^= 0x01; q[q.length-1] ^= 0x80;
    const v = new DataView(q.buffer);
    for (let o = 0; o < q.length; o += rate) { for (let i = 0; i < rate/4; i++) s[i] ^= v.getUint32(o+4*i, true); f(s); }
    const out = new Uint8Array(32), ov = new DataView(out.buffer); for (let i = 0; i < 8; i++) ov.setUint32(4*i, s[i], true); return out;
  }
  const hex = b => Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
  const USDG = '0x5fc5360d0400a0fd4f2af552add042d716f1d168';
  const zero = '0x' + '00'.repeat(20);
  const fields = {
    version: 8, chainId: 64, recipient: 'address', refundTo: 'address', inputToken: 'address',
    minDepositTotal: 128, maxDepositTotal: 128, feeBudgetTotal: 128, execFeePerSlice: 128,
    cancelOrRefundFee: 128, slices: 8, stepDownBps: 16, intervalSec: 32, deadline: 64,
    cancelHash: 'bytes32', nonce: 64,
  };
  const legFields = {
    token: 'address', weightBps: 16, maxPriceX36: 256, fee1: 24, tickSpacing1: -24, hooks1: 'address',
    fee2: 24, tickSpacing2: -24, hooks2: 'address',
  };
  const abiType = t => typeof t === 'string' ? t : (t < 0 ? 'int' : 'uint') + Math.abs(t);
  const types = schema => Object.values(schema).map(abiType).join(',');
  const SPEC_TYPE = '(' + types(fields) + ',(' + types(legFields) + ')[])';

  function requireValue(condition, reason = 'InvalidSpec') {
    if (!condition) throw new RangeError(reason);
  }
  function integer(v) {
    requireValue(typeof v === 'bigint' || Number.isSafeInteger(v) ||
      (typeof v === 'string' && /^-?[0-9]+$/.test(v)), 'Expected an integer');
    return BigInt(v);
  }
  function checked(v, width) {
    const n = integer(v);
    const signed = width < 0;
    const limit = 1n << BigInt(Math.abs(width) - (signed ? 1 : 0));
    requireValue(n >= (signed ? -limit : 0n) && n < limit, 'Out of range for ' + abiType(width));
    return n;
  }
  function unhex(h, length) {
    requireValue(typeof h === 'string' && /^0x(?:[\da-fA-F]{2})*$/.test(h) &&
      (length === undefined || h.length === 2 + 2 * length), 'Invalid hex bytes');
    const out = new Uint8Array((h.length - 2) / 2);
    for (let i = 0; i < out.length; i++) out[i] = parseInt(h.slice(i * 2 + 2, i * 2 + 4), 16);
    return out;
  }
  function cat(...parts) {
    const bytes = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
    let offset = 0;
    for (const part of parts) { bytes.set(part, offset); offset += part.length; }
    return bytes;
  }
  function word(v, width = 256) {
    const n = checked(v, width);
    return unhex('0x' + BigInt.asUintN(256, n).toString(16).padStart(64, '0'));
  }
  const int24Word = n => word(n, -24);
  const k256 = b => '0x' + hex(keccak(typeof b === 'string' ? new TextEncoder().encode(b) : b));

  function checksum(address) {
    const lower = hex(unhex(address, 20));
    const hash = k256(lower).slice(2);
    return '0x' + Array.from(lower, (c, i) => parseInt(hash[i], 16) >= 8 ? c.toUpperCase() : c).join('');
  }
  function addressOf(value) {
    const body = hex(unhex(value, 20));
    const raw = value.slice(2);
    requireValue(raw === body || raw === body.toUpperCase() || value === checksum(value), 'Address checksum');
    return '0x' + body;
  }
  function decodeRecord(record, schema, hasLegs = false) {
    requireValue(record && typeof record === 'object' && !Array.isArray(record));
    const keys = Object.keys(schema);
    requireValue(Object.keys(record).length === keys.length + Number(hasLegs));
    const normalized = {};
    for (const key of keys) {
      requireValue(Object.hasOwn(record, key));
      const [type, value] = [schema[key], record[key]];
      if (type === 'address') normalized[key] = addressOf(value);
      else if (type === 'bytes32') normalized[key] = '0x' + hex(unhex(value, 32));
      else normalized[key] = checked(value, type);
    }
    return normalized;
  }
  function minimumSlice(weights) {
    requireValue(Array.isArray(weights) && weights.length > 0 && weights.length <= 10);
    let sum = 0n, minimum = BigInt(weights.length);
    for (let i = 0; i < weights.length; ++i) {
      const w = checked(weights[i], 16);
      requireValue(w > 0n);
      sum += w;
      // The final leg receives the entire remainder.
      if (i + 1 < weights.length) {
        const needed = (9999n + w) / w;
        if (needed > minimum) minimum = needed;
      }
    }
    requireValue(sum === 10000n);
    return minimum;
  }
  function minimumDeposit(maximum, budget, slices, weights, toleranceBps = 100) {
    const max = checked(maximum, 128), b = checked(budget, 128);
    const n = checked(slices, 8), t = checked(toleranceBps, 16);
    requireValue(n >= 1n && n <= 24n && t <= 10000n);
    const floor = b + n * minimumSlice(weights);
    requireValue(floor <= max);
    const lower = (max * (10000n - t) + 9999n) / 10000n;
    return lower < floor ? floor : lower;
  }
  function priceX36(numerator, denominator, decimals) {
    const p = integer(numerator), q = integer(denominator), d = checked(decimals, 8);
    requireValue(p > 0n && q > 0n);
    const price = checked(p * 10n ** 42n / (q * 10n ** d), 256);
    requireValue(price > 0n, 'ZeroPriceCap');
    return price;
  }
  function validateSpec(spec) {
    const s = decodeRecord(spec, fields, true);
    requireValue(Object.hasOwn(spec, 'legs') && Array.isArray(spec.legs) &&
      spec.legs.length >= 1 && spec.legs.length <= 10);
    requireValue(s.version === 2n && s.chainId === 4663n && s.inputToken === USDG);
    requireValue(s.recipient !== zero && s.refundTo !== zero && BigInt(s.cancelHash) !== 0n);
    const n = s.slices, step = s.stepDownBps;
    requireValue(n >= 1n && n <= 24n);
    requireValue(n === 1n ? step === 0n :
      step <= 2000n && (n - 1n) * step < 10000n && (s.intervalSec >= 60n || step >= 50n));
    const b = s.feeBudgetTotal, e = s.execFeePerSlice;
    requireValue(b >= n * e && b >= (n - 1n) * e + s.cancelOrRefundFee, 'BudgetTooSmall');
    requireValue(s.minDepositTotal > b && s.minDepositTotal <= s.maxDepositTotal);
    const seen = new Set();
    s.legs = Array.from(spec.legs, leg => {
      const l = decodeRecord(leg, legFields);
      requireValue(l.maxPriceX36 * (10000n - (n - 1n) * step) >= 10000n, 'ZeroPriceCap');
      requireValue(l.token !== zero && l.token !== USDG && l.tickSpacing1 >= 0n && l.tickSpacing2 > 0n);
      requireValue(l.tickSpacing1 !== 0n || (l.fee1 === 0n && l.hooks1 === zero));
      requireValue(!seen.has(l.token), 'DuplicateLegToken');
      seen.add(l.token);
      return l;
    });
    requireValue((s.minDepositTotal - b) / n >= minimumSlice(s.legs.map(l => l.weightBps)));
    return s;
  }
  function encodeRecord(record, schema) {
    return Object.entries(schema).map(([field, type]) => {
      if (type === 'address') return word(BigInt(record[field]));
      if (type === 'bytes32') return unhex(record[field], 32);
      return word(record[field], type);
    });
  }
  function encodeSpec(spec) {
    const s = validateSpec(spec);
    const head = encodeRecord(s, fields);
    return cat(word(32), ...head, word((head.length + 1) * 32), word(s.legs.length),
      ...s.legs.flatMap(leg => encodeRecord(leg, legFields)));
  }
  function cloneInit(implementation) {
    const address = addressOf(implementation);
    requireValue(address !== zero);
    return unhex('0x3d602d80600a3d3981f3363d3d373d3d3d363d73' + address.slice(2) + '5af43d82803e903d91602b57fd5bf3');
  }
  function create2(factory, salt, initHash) {
    const address = addressOf(factory);
    requireValue(address !== zero);
    const digest = k256(cat(Uint8Array.of(255), unhex(address, 20), unhex(salt, 32), unhex(initHash, 32)));
    return checksum('0x' + digest.slice(-40));
  }
  function portOf(factory, implementation, spec) {
    const enc = encodeSpec(spec), salt = k256(enc), init = k256(cloneInit(implementation));
    return { enc, salt, init, port: create2(factory, salt, init) };
  }
  return Object.freeze({ USDG, SPEC_TYPE, k256, hex, unhex, int24Word, checksum, cloneInit, create2,
    validateSpec, minimumDeposit, priceX36, encodeSpec, portOf });
})();
