# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# TODO(developer): Set your name
# Copyright © 2023 <your name>

# Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
# documentation files (the “Software”), to deal in the Software without restriction, including without limitation
# the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

# The above copyright notice and this permission notice shall be included in all copies or substantial portions of
# the Software.

# THE SOFTWARE IS PROVIDED “AS IS”, WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
# THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
# THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
# DEALINGS IN THE SOFTWARE.


import time

# Bittensor
import bittensor as bt

# import base validator class which takes care of most of the boilerplate
from template.base.validator import BaseValidatorNeuron

# Bittensor Validator Template:
from template.validator import forward


class Validator(BaseValidatorNeuron):
    """
    Your validator neuron class. You should use this class to define your validator's behavior. In particular, you should replace the forward function with your own logic.

    This class inherits from the BaseValidatorNeuron class, which in turn inherits from BaseNeuron. The BaseNeuron class takes care of routine tasks such as setting up wallet, subtensor, metagraph, logging directory, parsing config, etc. You can override any of the methods in BaseNeuron if you need to customize the behavior.

    This class provides reasonable default behavior for a validator such as keeping a moving average of the scores of the miners and using them to set weights at the end of each epoch. Additionally, the scores are reset for new hotkeys at the end of each epoch.
    """

    def __init__(self, config=None):
        super(Validator, self).__init__(config=config)

        bt.logging.info("load_state()")
        self.load_state()

        # TODO(developer): Anything specific to your use case you can do here

    async def forward(self):
        """
        Validator forward pass. Consists of:
        - Generating the query
        - Querying the miners
        - Getting the responses
        - Rewarding the miners
        - Updating the scores
        """
        # TODO(developer): Rewrite this function based on your protocol definition.
        result = await forward(self)
        self.last_round_at = time.time()  # watched by the main loop below (konnex/033)
        return result


# The main function parses the configuration and runs the validator.
if __name__ == "__main__":
    import os
    with Validator() as validator:
        while True:
            # 2026-12-10 konnex/033: on 2026-11-19 a chain RPC timeout killed the run thread while this loop kept
            # printing "Validator running..." for 20 days (no rounds, no weights). Exit so docker restarts us.
            thread = getattr(validator, "thread", None)
            if thread is not None and not thread.is_alive():
                bt.logging.error("Validator background thread died; exiting for a docker restart.")
                os._exit(1)
            # A round (forward + sleep + sync/set_weights) must finish at least every 3 forward_sleep periods.
            stale_after = 3 * float(validator.config.neuron.forward_sleep) + 900
            last = getattr(validator, "last_round_at", None) or getattr(validator, "started_at", None)
            if last is None:
                validator.started_at = time.time()
            elif time.time() - last > stale_after:
                bt.logging.error(f"No validation round for {time.time() - last:.0f}s; exiting for a docker restart.")
                os._exit(1)
            bt.logging.info(f"Validator running... {time.time()}")
            time.sleep(5)
