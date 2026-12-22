// Runs in a fresh document alongside the browser encoder.
function checkEncoder(fixture, clones) {
  let checks = 0;
  function check(condition, message) {
    if (!condition) throw new Error(message);
    checks++;
  }
  function rejects(fn, message) {
    let rejected = false;
    try { fn(); } catch (e) { rejected = e instanceof RangeError; }
    check(rejected, message);
  }
  check(DmaV2.SPEC_TYPE === fixture.canonicalType, 'canonical type');
  check(DmaV2.k256('') === '0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470', 'Keccak');
  const vectors = fixture.vectors.map((v, i) => {
    const { enc, salt, init, port } = DmaV2.portOf(fixture.factory, fixture.implementation, v.spec);
    check(enc.length === v.bytes && '0x' + DmaV2.hex(enc) === v.encoded, 'full tuple');
    check(salt === v.salt && init === fixture.initHash && port === v.port, 'fixed deployment');
    const actual = clones[i];
    const again = DmaV2.portOf(actual.factory, actual.implementation, DmaV2.validateSpec(v.spec));
    check(again.port.toLowerCase() === actual.port && again.salt === actual.salt, 'factory');
    const code = DmaV2.cloneInit(actual.implementation);
    check(code.length === 55 && DmaV2.hex(code.slice(10)) === actual.runtime &&
      again.init === actual.initHash, 'immutable runtime');
    return [v.name, enc.length, salt, port, again.port];
  });
  const sample = fixture.vectors[0].spec;
  const mixed = fixture.vectors[1].spec;
  function mustChange(s, update) {
    const copy = structuredClone(s);
    update(copy);
    const original = DmaV2.portOf(fixture.factory, fixture.implementation, s);
    const changed = DmaV2.portOf(fixture.factory, fixture.implementation, copy);
    check(original.salt !== changed.salt && original.port !== changed.port, 'commitment');
  }
  mustChange(mixed, s => { s.legs[0].weightBps = 3999; s.legs[1].weightBps = 6001; });
  mustChange(mixed, s => s.legs.reverse());
  mustChange(sample, s => s.nonce = 0n);
  mustChange(sample, s => s.minDepositTotal = 13970000);
  mustChange(sample, s => s.legs[0].maxPriceX36 = BigInt(s.legs[0].maxPriceX36) + 1n);
  const zero = '0x' + '00'.repeat(20);
  for (const [k, v] of [
    ['chainId', 99901], ['version', 1], ['inputToken', sample.recipient], ['recipient', zero],
    ['refundTo', zero], ['recipient', '0xabc'], ['recipient', '0x' + 'z'.repeat(40)],
    ['cancelHash', '0x' + 'aa'.repeat(31)], ['cancelHash', '0x' + '00'.repeat(32)],
    ['nonce', 2n ** 64n], ['nonce', 9007199254740992], ['nonce', NaN], ['nonce', '-1'],
    ['nonce', '1e4'], ['nonce', ''], ['nonce', true], ['nonce', undefined], ['deadline', -1],
    ['minDepositTotal', 50000], ['minDepositTotal', 14000001], ['maxDepositTotal', 2n ** 128n],
    ['execFeePerSlice', 50001], ['cancelOrRefundFee', 50001], ['slices', 25], ['slices', 0],
    ['intervalSec', 2n ** 32n], ['stepDownBps', 50], ['legs', []], ['legs', new Array(11).fill(sample.legs[0])],
    ['cancelSecret', 'synthetic-only'],
  ]) rejects(() => DmaV2.encodeSpec({ ...sample, [k]: v }), k);
  for (const [k, v] of [
    ['tickSpacing1', -1], ['tickSpacing2', 0], ['tickSpacing2', 8388608], ['hooks1', sample.recipient],
    ['fee1', 1], ['fee2', 16777216], ['weightBps', 0], ['weightBps', 10001], ['maxPriceX36', 0],
    ['maxPriceX36', 2n ** 256n], ['token', zero], ['token', sample.inputToken], ['hooks2', '0x1234'],
  ]) rejects(() => DmaV2.encodeSpec({ ...sample, legs: [{ ...sample.legs[0], [k]: v }] }), k);
  for (const k of Object.keys(sample)) {
    const missing = { ...sample };
    delete missing[k];
    rejects(() => DmaV2.encodeSpec(missing), 'missing ' + k);
  }
  const old = { ...sample, principalTotal: '13950000' };
  delete old.version;
  delete old.chainId;
  rejects(() => DmaV2.portOf(fixture.factory, fixture.implementation, old), 'legacy order');
  const dup = structuredClone(mixed);
  dup.legs[1].token = dup.legs[0].token;
  rejects(() => DmaV2.encodeSpec(dup), 'duplicate token');
  const dust = structuredClone(mixed);
  dust.legs[0].maxPriceX36 = 1n;
  rejects(() => DmaV2.encodeSpec(dust), 'zero last price');
  const skew = structuredClone(mixed);
  skew.legs[0].weightBps = 1;
  skew.legs[1].weightBps = 9999;
  skew.minDepositTotal = 150006;
  rejects(() => DmaV2.encodeSpec(skew), 'zero first leg');
  skew.legs.reverse();
  check(DmaV2.encodeSpec(skew).length === 1184, 'last remainder');
  check(DmaV2.hex(DmaV2.int24Word(-1)) === 'f'.repeat(64), 'sign extension');
  check(DmaV2.hex(DmaV2.int24Word(-8388608)) === 'f'.repeat(58) + '800000', 'int24 min');
  rejects(() => DmaV2.int24Word(8388608), 'int24 max + 1');
  rejects(() => DmaV2.int24Word(-8388609), 'int24 min - 1');
  check(DmaV2.minimumDeposit(14000001, 50000, 1, [10000]) === 13860001n, 'round up');
  check(DmaV2.minimumDeposit(14000000, 50000, 1, [10000], 0) === 14000000n, 'exact');
  check(DmaV2.minimumDeposit(14000000, 50000, 1, [10000], 200) === 13720000n, 'two percent');
  check(DmaV2.minimumDeposit(300150000, 150000, 3, [10000]) === 297148500n, 'one percent');
  check(DmaV2.minimumDeposit(20001, 0, 2, [1, 9999]) === 20000n, 'positive inputs');
  rejects(() => DmaV2.minimumDeposit(19999, 0, 2, [1, 9999]), 'impossible inputs');
  check(DmaV2.priceX36(17, 100, 18) === 170000n * 10n ** 18n, 'exact price');
  check(DmaV2.priceX36(1n, 3n, 8) === 10n ** 34n / 3n, 'price floor');
  return { checks, vectors };
}
