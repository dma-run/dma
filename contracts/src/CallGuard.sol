// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

abstract contract CallGuard {
    bool private transient entered;

    modifier nonReentrant() {
        if (entered) revert();
        entered = true;
        _;
        entered = false;
    }
}
