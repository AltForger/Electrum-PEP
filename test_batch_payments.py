from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

from embit import bip32, ec, script
from embit.psbt import PSBT
from embit.transaction import Transaction, TransactionInput, TransactionOutput
from PyQt6 import QtCore, QtWidgets as W

from desktop_wallet import (COIN, DUST, Coin, Snapshot, Wallet, coins, destination_script,
                            estimated_fee, prepare, prepare_many, validate_recipients, broadcast)
from pep_psbt import inspect, sign
from pep_qt import MainWindow
from pep_i18n import set_ui_language


class BatchPayments(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.wallet = Wallet.create(self.root / "wallet", "abandon " * 11 + "about", "test", "mainnet")
        self.recipients = [(self.wallet.address(0, 1), COIN), (self.wallet.address(0, 2), 2 * COIN)]

    def funding(self, wallet=None, values=(5 * COIN,)):
        wallet = wallet or self.wallet
        parent = Transaction(vin=[TransactionInput(b"a" * 32, 0)], vout=[
            TransactionOutput(value, script.Script(destination_script(wallet.address(0, 0), "mainnet")))
            for value in values])
        utxos = [Coin(parent.txid().hex(), i, out.value, 0, 0) for i, out in enumerate(parent.vout)]
        return parent, Snapshot(sum(values), 0, utxos, [1, 4])

    def signed_plan(self, recipients=None, values=(5 * COIN,)):
        parent, snap = self.funding(values=values)
        with patch("mainnet_electrum.raw_transaction", return_value=parent.to_string()):
            plan = prepare_many(self.wallet, snap, recipients or self.recipients)
        return parent, snap, plan, Transaction.from_string(plan["hex"])

    def test_batch_outputs_change_signatures_and_electrum_broadcast(self):
        parent, snap, plan, tx = self.signed_plan(values=(2 * COIN, 2 * COIN))
        self.assertEqual(len(tx.vin), 2)
        self.assertEqual(len(tx.vout), 3)
        for out, (addr, amount) in zip(tx.vout, self.recipients):
            self.assertEqual(out.value, amount)
            self.assertEqual(out.script_pubkey.data, destination_script(addr, "mainnet"))
        self.assertEqual(tx.vout[-1].script_pubkey.data, destination_script(self.wallet.address(1, 4), "mainnet"))
        self.assertEqual(sum(out.value for out in tx.vout) + plan["fee"], snap.confirmed)
        self.assertEqual(plan["amount"], 3 * COIN)
        self.assertEqual(plan["fee"], estimated_fee(2, COIN // 100, output_count=3))
        self.assertGreaterEqual(plan["fee"] * 1000, len(tx.serialize()) * (COIN // 100))
        self.assertEqual(tx.txid().hex(), plan["txid"])
        for index, txin in enumerate(tx.vin):
            data = txin.script_sig.data
            signature = ec.Signature.parse(data[1:data[0]])
            key = ec.PublicKey.parse(data[data[0] + 2:])
            digest = tx.sighash_legacy(index, parent.vout[txin.vout].script_pubkey)
            self.assertTrue(key.verify(signature, digest))
            tx.vout[1].value += 1
            self.assertFalse(key.verify(signature, tx.sighash_legacy(index, parent.vout[txin.vout].script_pubkey)))
            tx.vout[1].value -= 1
        import mainnet_electrum
        client = Mock()
        client.call.side_effect = [mainnet_electrum.ServerError("not found"), plan["txid"]]
        broadcast(plan, "mainnet", run=lambda fn: fn(client))
        client.call.assert_called_with("blockchain.transaction.broadcast", [plan["hex"]])

    def test_single_recipient_remains_compatible(self):
        parent, snap = self.funding()
        with patch("mainnet_electrum.raw_transaction", return_value=parent.to_string()):
            self.assertEqual(prepare(self.wallet, snap, *self.recipients[0]),
                             prepare_many(self.wallet, snap, self.recipients[:1]))

    def test_invalid_row_rejects_entire_payment_before_fetching_inputs(self):
        _, snap = self.funding()
        invalid = [[], self.recipients * 51, [("bad", COIN)]]
        invalid += [[(self.wallet.address(0, 0), value)]
                    for value in (0, -1, DUST - 1, 1.5, True, 10**11 * COIN)]
        invalid += [[(addr, 6 * 10**10 * COIN) for addr, _ in self.recipients]]
        invalid += [self.recipients + [("bad", COIN)]]
        with patch("mainnet_electrum.raw_transaction") as fetch:
            for recipients in invalid:
                with self.subTest(recipients=recipients), self.assertRaises(ValueError):
                    prepare_many(self.wallet, snap, recipients)
            fetch.assert_not_called()

    def test_no_change_and_dust_added_to_fee(self):
        fee = estimated_fee(1, COIN // 100, output_count=3)
        for dust in (0, DUST - 1):
            with self.subTest(dust=dust):
                _, snap, plan, tx = self.signed_plan(values=(3 * COIN + fee + dust,))
                self.assertEqual(len(tx.vout), 2)
                self.assertEqual(plan["fee"], fee + dust)
                self.assertEqual(sum(out.value for out in tx.vout) + plan["fee"], snap.confirmed)

    def test_frozen_inputs_excluded_and_insufficient_balance(self):
        parent, snap = self.funding(values=(5 * COIN, 4 * COIN))
        self.wallet.set_coin_frozen(snap.utxos[0].outpoint, True)
        with patch("mainnet_electrum.raw_transaction", return_value=parent.to_string()):
            plan = prepare_many(self.wallet, snap, self.recipients)
            tx = Transaction.from_string(plan["hex"])
            self.assertEqual([i.vout for i in tx.vin], [1])
            with self.assertRaises(ValueError):
                prepare_many(self.wallet, snap, self.recipients + [(self.recipients[0][0], COIN)])
            self.wallet.set_coin_frozen(snap.utxos[1].outpoint, True)
            with self.assertRaises(ValueError):
                self.wallet.check_signed_payment(plan)

    def test_hundred_recipients_and_duplicate_addresses(self):
        recipients = [(self.recipients[0][0], DUST)] * 100
        _, _, plan, tx = self.signed_plan(recipients)
        self.assertEqual(len(tx.vout), 101)
        self.assertEqual(plan["amount"], COIN)
        self.assertGreaterEqual(plan["fee"] * 1000, len(tx.serialize()) * (COIN // 100))

    def test_watch_only_psbt_and_multisig_batch(self):
        a, b = [bip32.HDKey.from_seed(letter * 32) for letter in (b"a", b"b")]
        for multisig in (False, True):
            public_doc = dict(master=a.to_public().to_base58())
            cold_doc = dict(master=a.to_base58())
            if multisig:
                public_doc = dict(kind="multisig", master=a.to_base58(), threshold=2,
                                  cosigners=[b.to_public().to_base58()])
                cold_doc = dict(kind="multisig", master=b.to_base58(), threshold=2,
                                cosigners=[a.to_public().to_base58()])
            watch = Wallet.create_with_keys(self.root / f"watch-{multisig}", public_doc, "test")
            cold = Wallet.create_with_keys(self.root / f"cold-{multisig}", cold_doc, "test")
            parent, snap = self.funding(watch)
            with patch("mainnet_electrum.raw_transaction", return_value=parent.to_string()):
                prepared = prepare_many(watch, snap, self.recipients)
            partial = sign(watch, PSBT.from_base64(prepared["psbt"]))
            self.assertIn("psbt", partial)
            packet = PSBT.from_base64(partial["psbt"])
            outputs, fee = inspect(cold, packet)
            self.assertEqual(outputs[:2], self.recipients)
            complete = sign(cold, packet)
            tx = Transaction.from_string(complete["hex"])
            self.assertEqual(len(tx.vout), 3)
            self.assertEqual(sum(o.value for o in tx.vout) + fee, snap.confirmed)
            self.assertGreaterEqual(fee * 1000, len(tx.serialize()) * (COIN // 100))
            self.assertEqual(len(complete["outputs"]), 3)


class BatchUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_rows_drafts_legacy_drafts_locale_and_confirmation(self):
        with TemporaryDirectory() as tmp, patch.object(MainWindow, "refresh"), patch.object(MainWindow, "check_updates"):
            root = Path(tmp)
            wallet = Wallet.create(root / "wallet", "abandon " * 11 + "about", "test", "mainnet")
            settings = QtCore.QSettings(str(root / "ui.ini"), QtCore.QSettings.Format.IniFormat)
            for locale in ("en-US", "ru-RU"):
                set_ui_language([locale])
                window = MainWindow(wallet, root, settings)
                try:
                    self.assertEqual(window.add_recipient_button.text(), "Добавить получателя" if locale.startswith("ru") else "Add recipient")
                    first, second = wallet.address(0, 1), wallet.address(0, 2)
                    window.payto.setText(first)
                    window.amount.setText("1")
                    window.add_recipient(second, "2.5")
                    self.assertFalse(window.max_button.isEnabled())
                    self.assertTrue(window.send_total.text().endswith("3.5"))
                    expected = [(first, COIN), (second, 250000000)]
                    self.assertEqual(window.send_fields()[0], expected)
                    window.save_draft()
                    window.clear_send()
                    self.assertEqual(window.recipients.rowCount(), 1)
                    window.load_draft(window.drafts.topLevelItem(0))
                    self.assertEqual(window.send_fields()[0], expected)
                    reopened = Wallet.open(root / "wallet", "test", "mainnet")
                    self.assertEqual(len(reopened.document["drafts"][0]["recipients"]), 2)
                    legacy = dict(address=first, amount=COIN, description="old")
                    wallet.document["drafts"].append(legacy)
                    window.render_saved()
                    window.load_draft(window.drafts.topLevelItem(window.drafts.topLevelItemCount()-1))
                    self.assertEqual(window.send_fields(), ([(first, COIN)], "old"))
                    window.add_recipient(second, "")
                    with self.assertRaises(ValueError):
                        window.send_fields()
                    window.remove_recipient_button.click()
                    self.assertEqual(window.recipients.rowCount(), 1)
                    self.assertTrue(window.max_button.isEnabled())
                    plan = dict(recipients=[dict(address=a, amount=n) for a, n in expected], fee=10000)
                    reviewed = []
                    def review():
                        dialog = W.QApplication.activeModalWidget()
                        listing = dialog.findChild(W.QTreeWidget)
                        reviewed.append((listing.topLevelItemCount(), listing.topLevelItem(1).text(0)))
                        dialog.findChild(W.QDialogButtonBox).button(W.QDialogButtonBox.StandardButton.No).click()
                    QtCore.QTimer.singleShot(0, review)
                    self.assertFalse(window.confirm_payment(plan, "test"))
                    self.assertEqual(reviewed, [(2, second)])
                finally:
                    window.close()
                    set_ui_language(["en"])
