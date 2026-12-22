// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

interface IERC20 {
    function balanceOf(address account) external view returns (uint256);
    function transfer(address recipient, uint256 amount) external returns (bool);
}

library TokenTransfer {
    function send(address token, address recipient, uint256 amount) internal {
        if (amount == 0) return;
        (bool success, bytes memory result) = token.call(abi.encodeCall(IERC20.transfer, (recipient, amount)));
        if (!success) {
            assembly ("memory-safe") {
                revert(add(result, 0x20), mload(result))
            }
        }
        if (result.length == 0) {
            if (token.code.length == 0) revert();
        } else if (result.length < 32 || !abi.decode(result, (bool))) {
            revert();
        }
    }
}
