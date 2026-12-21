// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// @notice Subset of Multicall3 (aggregate3 + getBasefee) with the canonical ABI, deployed ONLY on the local
///         simulation chain. On Base the bot uses the canonical Multicall3 at 0xcA11bde05977b3631167028862bE2a173976CA11.
contract SimMulticall3 {
    struct Call3 {
        address target;
        bool allowFailure;
        bytes callData;
    }

    struct Result {
        bool success;
        bytes returnData;
    }

    error CallFailed(uint256 index);

    function aggregate3(Call3[] calldata calls) external payable returns (Result[] memory returnData) {
        uint256 length = calls.length;
        returnData = new Result[](length);
        for (uint256 i = 0; i < length; ++i) {
            Call3 calldata c = calls[i];
            (bool ok, bytes memory ret) = c.target.call(c.callData);
            if (!ok && !c.allowFailure) revert CallFailed(i);
            returnData[i] = Result({success: ok, returnData: ret});
        }
    }

    function getBasefee() external view returns (uint256) {
        return block.basefee;
    }
}
