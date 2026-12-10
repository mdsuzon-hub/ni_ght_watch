import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from engine import BUILTINS, FEATURES
from rules_compiler import CompileError, compile_ruleset, compile_text, _facts

# (text, expected_when, expected_then_optional, expected_stop_optional)
CASES = [
    # --- Original 10 baseline cases ---
    (
        "If it is not the case that the customer is elderly, and the amount is more than 5000 Taka, "
        "decline it with no fraud reason and keep checking the rest.",
        {"all": [
            {"not": {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"}},
            {"fact": "event.amount", "op": "gt", "value": 5000},
        ]},
        {"decision": "DECLINE", "reason": "NONE", "freeze": False},
        False,
    ),
    (
        "Hold it for the analysts as card testing, and keep checking the rest, if the card has made "
        "3 or more earlier card payments in the 5 minutes before this one.",
        {"fact": "f.card_cnt_5m", "op": "gte", "value": 3},
        {"decision": "HOLD", "reason": "CARD_TESTING"},
        False,
    ),
    (
        'When the transfer was sent by RTGS and the memo contains any of these, ignoring case: "loan", "Zakat", '
        "approve it with no fraud reason and don't check any further rules.",
        {"all": [
            {"fact": "event.rail", "op": "eq", "value": "RTGS"},
            {"fact": "event.memo", "op": "contains_any", "value": ["loan", "Zakat"]},
        ]},
        {"decision": "APPROVE", "reason": "NONE"},
        True,
    ),
    (
        'If both the merchant country is none of these: "BD" and the entry mode is online, '
        "hold it as card testing, and keep checking the rest.",
        {"all": [
            {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"},
        ]},
        {"decision": "HOLD", "reason": "CARD_TESTING"},
        False,
    ),
    (
        "Decline it as mule activity, freeze the account, and don't check any further rules, "
        'when any one of these is true: the hour is 2 or less, the payee is something other than "X-1" ... ',
        {"any": [
            {"fact": "txn.hour", "op": "lte", "value": 2},
            {"fact": "event.counterparty.account_id", "op": "neq", "value": "X-1"},
        ]},
        {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
        True,
    ),
    (
        "If aged 60 or more and the customer was last active 365 days ago or more, "
        "decline it as a dormant reactivation, and keep checking the rest.",
        {"all": [
            {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
            {"fact": "event.customer.last_active_days", "op": "gte", "value": 365},
        ]},
        {"decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": False},
        False,
    ),
    (
        "Decline it as a social engineering scam and don't check any further rules if the risk score is 80 or more.",
        {"fact": "unknown.fact", "op": "gte", "value": 80},
        {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        True,
    ),
    (
        "Hold it as mule activity and keep checking the rest if the number of different accounts "
        "that sent to the same payee in the 30 minutes before this one, counting this one, is at least 3.",
        {"fact": "f.cp_senders_30m", "op": "gte", "value": 3},
        {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
        False,
    ),
    (
        "If the amount is equal to the number 1, approve it with no fraud reason and keep checking the rest.",
        {"fact": "event.amount", "op": "eq", "value": 1},
        {"decision": "APPROVE", "reason": "NONE"},
        False,
    ),
    (
        "If the payee has been confirmed as a fraudster, decline it as mule activity, "
        "freeze the account, and don't check any further rules.",
        {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
        {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
        True,
    ),

    # --- Night 0 official rules (R-1 & R-2) ---
    (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have "
        "never paid before, and on top of both of those either the amount is 50000 Taka or more or the account "
        "has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
        "in the 10 minutes before this one, then decline it as an account takeover, freeze the account, "
        "and don't check any further rules.",
        {"all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {"any": [
                {"fact": "event.amount", "op": "gte", "value": 50000},
                {"fact": "f.out_count_10m", "op": "gte", "value": 1},
            ]},
        ]},
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),
    (
        "Decline it as an account takeover and freeze the account when three things come together: the "
        "customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has "
        "never paid before, and either the amount is at least 50000 Taka or this account already made at least "
        "1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before "
        "this one. Once that matches, don't check any further rules.",
        {"all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {"any": [
                {"fact": "event.amount", "op": "gte", "value": 50000},
                {"fact": "f.out_count_10m", "op": "gte", "value": 1},
            ]},
        ]},
        {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        True,
    ),

    # --- ALL 11 60m features + 60m edge cases ---
    # 1. f.out_cnt_60m (including "total number" & without "outgoing" word & "before it")
    (
        "If the total number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
        "from the same account in the 60 minutes before it is 5 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_cnt_60m", "op": "gte", "value": 5},
        None,
        False,
    ),
    (
        "If the number of earlier transfers, MFS cash-outs, card payments or bill payments of the same account, "
        "whose time is in the 60 minutes before this event (both ends of the window included), is at least 4, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_cnt_60m", "op": "gte", "value": 4},
        None,
        False,
    ),
    # 2. f.out_sum_60m
    (
        "If the sum of the amounts over earlier transfers, MFS cash-outs, card payments or bill payments "
        "of the same account in the 60 minutes before this event is 100000 Taka or more, "
        "decline it as an account takeover and don't check any further rules.",
        {"fact": "f.out_sum_60m", "op": "gte", "value": 100000},
        None,
        True,
    ),
    # 3. f.failed_logins_60m (including "whose success equals false")
    (
        "If the number of earlier logins of the same customer whose success equals false, whose time is in the "
        "60 minutes before this event, is 3 or more, hold it as an account takeover and keep checking the rest.",
        {"fact": "f.failed_logins_60m", "op": "gte", "value": 3},
        None,
        False,
    ),
    # 4. f.cash_count_60m
    (
        "If the number of earlier MFS cash-outs of the same customer in the 60 minutes before this cash-out "
        "is 2 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.cash_count_60m", "op": "gte", "value": 2},
        None,
        False,
    ),
    # 5. f.cust_amt_60m (both "transfers or logins" and "logins and transfers" + "events without amount are skipped")
    (
        "If the sum of the amount over earlier transfers or logins of the same customer in the 60 minutes before "
        "this event, skipping events without an amount, is 75000 Taka or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.cust_amt_60m", "op": "gte", "value": 75000},
        None,
        False,
    ),
    # 6. f.dev_big_60m ("whose amount is 10000 Taka or more" + reversed "MFS cash-outs or transfers" + eq operator!)
    (
        "If the number of earlier MFS cash-outs or transfers of the same device whose amount is 10000 Taka or more "
        "in the 60 minutes before this event is equal to 2, decline it as mule activity and keep checking the rest.",
        {"fact": "f.dev_big_60m", "op": "eq", "value": 2},
        None,
        False,
    ),
    # 7. f.dev_people_60m (singular "customer ID", "logged in or made transfers")
    (
        "If the number of different values of the customer ID among earlier logins or transfers of the same device "
        "in the 60 minutes before this event is 3 or more, decline it as mule activity and don't check any further rules.",
        {"fact": "f.dev_people_60m", "op": "gte", "value": 3},
        None,
        True,
    ),
    (
        "If 2 or more distinct people logged in or made transfers on the same device in the last 60 minutes, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.dev_people_60m", "op": "gte", "value": 2},
        None,
        False,
    ),
    # 8. f.devices_60m (singular "device ID" + "same customer")
    (
        "If the number of different device IDs among earlier logins of the same customer in the 60 minutes "
        "before this event is 3 or more, hold it as an account takeover and keep checking the rest.",
        {"fact": "f.devices_60m", "op": "gte", "value": 3},
        None,
        False,
    ),
    # 9. f.payers_60m (excluding current event)
    (
        "If the number of different values of the sender's account among earlier transfers to the same payee "
        "in the 60 minutes before this event (not counting this one) is 4 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.payers_60m", "op": "gte", "value": 4},
        None,
        False,
    ),
    # 10. f.senders_to_cp_60m (parenthetical "(counting this transfer)" AND 2-sentence "The current event also counts.")
    (
        "If the number of different accounts among earlier transfers to the same payee in the 60 minutes "
        "before this event (counting this transfer) is 4 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4},
        None,
        False,
    ),
    (
        "If the number of different values of the customer's account among earlier transfers of the same payee "
        "account in the 60 minutes before this event is at least 3. The current event also counts if it qualifies. "
        "Hold it as mule activity and keep checking the rest.",
        {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 3},
        None,
        False,
    ),
    # 11. f.tr_max_60m (including `before this is missing or null` & `before this transfer`)
    (
        "If the largest amount among earlier transfers of the same account in the 60 minutes before this is missing or null, "
        "approve it with no fraud reason and keep checking the rest.",
        {"fact": "f.tr_max_60m", "op": "is_missing", "value": None},
        None,
        False,
    ),
    (
        "If the largest amount from the same account in the 60 minutes before this transfer is not equal to 5000, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.tr_max_60m", "op": "neq", "value": 5000},
        None,
        False,
    ),

    # --- Remaining 38 features so all 49 features are verified ---
    (
        "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 15 minutes before this event is 3 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_count_15m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 20 minutes before this event is 3 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_count_20m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 25 minutes before this event is 3 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_count_25m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 30 minutes before this event is 3 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_count_30m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 15 minutes before this event is 20000 Taka or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_sum_15m", "op": "gte", "value": 20000}, None, False,
    ),
    (
        "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 30 minutes before this event is 30000 Taka or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_sum_30m", "op": "gte", "value": 30000}, None, False,
    ),
    (
        "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 30 minutes before this event (including this one) is 30000 Taka or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 30000}, None, False,
    ),
    (
        "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 90 minutes before this event is 90000 Taka or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.out_sum_90m", "op": "gte", "value": 90000}, None, False,
    ),
    (
        "If the sum of amounts over earlier transfers of the same account whose payee's first-seen date is missing or null "
        "in the 90 minutes before this event is 40000 Taka or more, decline it as an account takeover and keep checking the rest.",
        {"fact": "f.out_new_sum_90m", "op": "gte", "value": 40000}, None, False,
    ),
    (
        "If the customer has failed to log in 2 or more times in the 20 minutes before this event, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.failed_logins_20m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the customer has failed to log in 2 or more times in the 25 minutes before this event, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.failed_25m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the customer has failed to log in 2 or more times in the 30 minutes before this event, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.failed_logins_30m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the customer has failed to log in 2 or more times in the 45 minutes before this event, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the number of earlier logins of the same device whose success equals false in the 30 minutes before this event "
        "is 3 or more, hold it as an account takeover and keep checking the rest.",
        {"fact": "f.dev_fail_30m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of different agents among earlier MFS cash-outs of the same account in the 90 minutes before this event, "
        "counting this one, is 3 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.agents_90m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of earlier bill payments of the same account in the 20 minutes before this event is 2 or more, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.bills_20m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the number of earlier card payments of the same card ID in the 10 minutes before this event is 3 or more, "
        "hold it as card testing and keep checking the rest.",
        {"fact": "f.card_count_10m", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of earlier card payments of the same card in the 15 minutes before this event is 4 or more, "
        "hold it as card testing and keep checking the rest.",
        {"fact": "f.card_txn_15m", "op": "gte", "value": 4}, None, False,
    ),
    (
        "If the number of earlier card payments of the same card in the 30 minutes before this event is 5 or more, "
        "hold it as card testing and keep checking the rest.",
        {"fact": "f.card_30m", "op": "gte", "value": 5}, None, False,
    ),
    (
        "If the number of earlier card payments of the same card whose amount is 100 Taka or less in the 10 minutes before "
        "this event is 2 or more, decline it as card testing and keep checking the rest.",
        {"fact": "f.small_card_10m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the largest amount among earlier card payments of the same card in the 30 minutes before this event is less than 200, "
        "hold it as card testing and keep checking the rest.",
        {"fact": "f.card_max_30m", "op": "lt", "value": 200}, None, False,
    ),
    (
        "If the largest amount among earlier card payments of the same card in the 120 minutes before this event "
        "(the current event also counts) is 10000 Taka or more, hold it as card testing and keep checking the rest.",
        {"fact": "f.card_max_120m", "op": "gte", "value": 10000}, None, False,
    ),
    (
        "If the largest amount among earlier MFS cash-outs of the same account in the 45 minutes before this event is 25000 or more, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.cash_max_45m", "op": "gte", "value": 25000}, None, False,
    ),
    (
        "If the number of earlier MFS cash-outs of the same account in the 10 minutes before this event is 2 or more, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.cashouts_10m", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the number of different accounts among earlier transfers of the same payee account in the 15 minutes before this event "
        "(counting this one) is 3 or more, hold it as mule activity and keep checking the rest.",
        {"fact": "f.senders_15m", "op": "gte", "value": 3}, None, False,
    ),
    (
        'If the memo of the latest earlier transfer of the same account is "test", '
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.last_memo", "op": "eq", "value": "test"}, None, False,
    ),
    (
        'If the memo of the latest earlier transfer or MFS cash-out of the same account contains any of "cash", "urgent", '
        "hold it as mule activity and keep checking the rest.",
        {"fact": "f.last_out_memo", "op": "contains_any", "value": ["cash", "urgent"]}, None, False,
    ),
    (
        'If how the customer\'s latest earlier password reset was done is "SMS_OTP", '
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.last_reset_method", "op": "eq", "value": "SMS_OTP"}, None, False,
    ),
    (
        "If the new device of the customer's latest earlier device change is missing or null, "
        "approve it with no fraud reason and keep checking the rest.",
        {"fact": "f.new_device", "op": "is_missing", "value": None}, None, False,
    ),
    (
        "If whole minutes, rounded down, from the latest earlier device change of the same customer to this event is 30 or less, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.mins_since_device_change", "op": "lte", "value": 30}, None, False,
    ),
    (
        "If the customer failed to log in 15 minutes ago or less, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.mins_since_fail", "op": "lte", "value": 15}, None, False,
    ),
    (
        "If whole minutes, rounded down, from the latest earlier login of the same customer whose success equals true "
        "to this event is 5 or less, approve it with no fraud reason and keep checking the rest.",
        {"fact": "f.mins_since_login", "op": "lte", "value": 5}, None, False,
    ),
    (
        "If whole minutes, rounded down, from the latest earlier transfer, MFS cash-out, card payment or bill payment "
        "of the same account to this event is 2 or less, hold it as mule activity and keep checking the rest.",
        {"fact": "f.mins_since_out", "op": "lte", "value": 2}, None, False,
    ),
    (
        "If the customer's password was reset 45 minutes ago or less, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "f.mins_since_reset", "op": "lte", "value": 45}, None, False,
    ),

    # --- All remaining Built-in Facts ---
    (
        "If what the customer could still spend from their account just before this event is less than 10000 Taka, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "account.balance", "op": "lt", "value": 10000}, None, False,
    ),
    (
        "If the transfer was made outside the customer's usual city, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "txn.geo_is_home", "op": "eq", "value": False}, None, False,
    ),
    (
        "If the amount as a percentage of the customer's average monthly outgoing is 200 or more, "
        "hold it as a social engineering scam and keep checking the rest.",
        {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 200}, None, False,
    ),
    (
        "If how many days ago, counted on a calendar in Dhaka, the customer first paid this payee is 3 or less, "
        "hold it as a social engineering scam and keep checking the rest.",
        {"fact": "counterparty.first_seen_days", "op": "lte", "value": 3}, None, False,
    ),
    (
        "If this customer saved this payee as a beneficiary 20 minutes ago or less, "
        "hold it as an account takeover and keep checking the rest.",
        {"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 20}, None, False,
    ),

    # --- Event Fields & Event Types disambiguation ---
    (
        "It is a transfer. Hold it as mule activity and keep checking the rest.",
        {"fact": "event.type", "op": "eq", "value": "TRANSFER"}, None, False,
    ),
    (
        "If it's a transfer sent by RTGS, approve it with no fraud reason and keep checking the rest.",
        {"fact": "event.rail", "op": "eq", "value": "RTGS"}, None, False,
    ),
    (
        "If it's a login that failed, approve it with no fraud reason and keep checking the rest.",
        {"fact": "event.success", "op": "eq", "value": False}, None, False,
    ),
    (
        "If the event type is one of these: transfer, MFS cash-out, card payment, or bill payment, "
        "approve it with no fraud reason and keep checking the rest.",
        {"fact": "event.type", "op": "in", "value": ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"]}, None, False,
    ),
    (
        'If the customer\'s own account at the bank is "A-113" and the customer is one of these: "C-113", "C-114", '
        "approve it with no fraud reason and keep checking the rest.",
        {"all": [
            {"fact": "event.account_id", "op": "eq", "value": "A-113"},
            {"fact": "event.customer.id", "op": "in", "value": ["C-113", "C-114"]},
        ]},
        None, False,
    ),
    (
        "If the customer's account age is 60 days or more and the customer is aged 60 years or more, "
        "approve it with no fraud reason and keep checking the rest.",
        {"all": [
            {"fact": "event.customer.account_age_days", "op": "gte", "value": 60},
            {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
        ]},
        None, False,
    ),
    (
        'If the saved payee\'s bank is "City Bank", the saved payee\'s name is "Karim", '
        'and the account saved as a payee is "X-9", approve it with no fraud reason and keep checking the rest.',
        {"all": [
            {"fact": "event.beneficiary.bank", "op": "eq", "value": "City Bank"},
            {"fact": "event.beneficiary.name", "op": "eq", "value": "Karim"},
            {"fact": "event.beneficiary.account_id", "op": "eq", "value": "X-9"},
        ]},
        None, False,
    ),
    (
        'If the payee\'s bank is "Eastern Bank", the payee\'s name is "Rakib", '
        "and the date this customer first paid this payee is missing or null, "
        "hold it as mule activity and keep checking the rest.",
        {"all": [
            {"fact": "event.counterparty.bank", "op": "eq", "value": "Eastern Bank"},
            {"fact": "event.counterparty.name", "op": "eq", "value": "Rakib"},
            {"fact": "event.counterparty.first_seen", "op": "is_missing", "value": None},
        ]},
        None, False,
    ),
    (
        'If the card used is "CARD-9", the merchant is "M-1", the merchant category is "GROCERY", '
        'and how the card was used is "POS", approve it with no fraud reason and keep checking the rest.',
        {"all": [
            {"fact": "event.card_id", "op": "eq", "value": "CARD-9"},
            {"fact": "event.merchant.id", "op": "eq", "value": "M-1"},
            {"fact": "event.merchant.category", "op": "eq", "value": "GROCERY"},
            {"fact": "event.entry_mode", "op": "eq", "value": "POS"},
        ]},
        None, False,
    ),
    (
        'If the agent is "AG-1", the kind of bill is "ELECTRICITY", who paid the salary is "ByteCorp", '
        'and where the remittance came from is "SA", approve it with no fraud reason and keep checking the rest.',
        {"all": [
            {"fact": "event.agent_id", "op": "eq", "value": "AG-1"},
            {"fact": "event.biller_category", "op": "eq", "value": "ELECTRICITY"},
            {"fact": "event.source", "op": "eq", "value": "ByteCorp"},
            {"fact": "event.source_country", "op": "eq", "value": "SA"},
        ]},
        None, False,
    ),
    (
        'If the previous device in this device change is "D-1", the device after the change is "D-2", '
        'the device used is "D-3", and how the password was reset is "CALL_CENTER", '
        "approve it with no fraud reason and keep checking the rest.",
        {"all": [
            {"fact": "event.old_device_id", "op": "eq", "value": "D-1"},
            {"fact": "event.new_device_id", "op": "eq", "value": "D-2"},
            {"fact": "event.device_id", "op": "eq", "value": "D-3"},
            {"fact": "event.method", "op": "eq", "value": "CALL_CENTER"},
        ]},
        None, False,
    ),
    (
        'If where this event was made is "Dhaka", the customer\'s usual city is "Rajshahi", '
        "and the customer's average monthly outgoing amount is 30000 Taka, "
        "approve it with no fraud reason and keep checking the rest.",
        {"all": [
            {"fact": "event.geo", "op": "eq", "value": "Dhaka"},
            {"fact": "event.customer.home_geo", "op": "eq", "value": "Rajshahi"},
            {"fact": "event.customer.avg_monthly_out", "op": "eq", "value": 30000},
        ]},
        None, False,
    ),
    (
        "If the seq of the earlier event the verdict is about is 4 and the analyst's verdict is fraud, "
        "approve it with no fraud reason and keep checking the rest.",
        {"all": [
            {"fact": "event.ref_seq", "op": "eq", "value": 4},
            {"fact": "event.verdict", "op": "eq", "value": "FRAUD"},
        ]},
        None, False,
    ),

    # --- Lists (quoted, unquoted enums/bands/ints, empty lists, strict types) ---
    (
        'If the transfer rail is one of these: "NPSB", "BEFTN", '
        'and the customer\'s age band is one of these: "18-25", "60+", '
        "approve it with no fraud reason and keep checking the rest.",
        {"all": [
            {"fact": "event.rail", "op": "in", "value": ["NPSB", "BEFTN"]},
            {"fact": "event.customer.age_band", "op": "in", "value": ["18-25", "60+"]},
        ]},
        None, False,
    ),
    (
        "If the transfer rail is one of these: NPSB, BEFTN, or RTGS, "
        "and the hour is one of these: 0, 1, 2, or 3, "
        "hold it as mule activity and keep checking the rest.",
        {"all": [
            {"fact": "event.rail", "op": "in", "value": ["NPSB", "BEFTN", "RTGS"]},
            {"fact": "txn.hour", "op": "in", "value": [0, 1, 2, 3]},
        ]},
        None, False,
    ),
    (
        "If the customer's age band is one of an empty list of values, which is never true, "
        "or the memo contains any of an empty list of values, ignoring case, which is never true, "
        "decline it with no fraud reason and keep checking the rest.",
        {"any": [
            {"fact": "event.customer.age_band", "op": "in", "value": []},
            {"fact": "event.memo", "op": "contains_any", "value": []},
        ]},
        None, False,
    ),
    (
        'If whether the payee is new equals the number 1 or the amount equals the string "7000", '
        "decline it with no fraud reason and keep checking the rest.",
        {"any": [
            {"fact": "counterparty.is_new", "op": "eq", "value": 1},
            {"fact": "event.amount", "op": "eq", "value": "7000"},
        ]},
        None, False,
    ),
    (
        "If all of an empty list of conditions are met, which is always true, "
        "and it's not the case that any one of an empty list of conditions is met, which is never true, "
        "approve it with no fraud reason and do not check any further rules.",
        {"all": [
            {"all": []},
            {"not": {"any": []}},
        ]},
        {"decision": "APPROVE", "reason": "NONE"},
        True,
    ),

    # --- Undefined 60m windows / undefined count features must map to unknown.* ---
    (
        "If the number of earlier logins of the same device whose success equals false in the 60 minutes "
        "before this event is 3 or more, hold it as an account takeover and keep checking the rest.",
        {"fact": "unknown.window", "op": "gte", "value": 3}, None, False,
    ),
    (
        "If the number of SIM swaps of the same customer in the 60 minutes before this event is 2 or more, "
        "decline it as an account takeover and keep checking the rest.",
        {"fact": "unknown.window", "op": "gte", "value": 2}, None, False,
    ),
    (
        "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account "
        "in the 60 minutes before this event, including this one, is 50000 Taka or more, "
        "hold it as mule activity and keep checking the rest.",
        {"fact": "unknown.window", "op": "gte", "value": 50000}, None, False,
    ),

    # --- Nested boolean grouping (`all of these:` inside `any one of these:` and `either` inside `all of these:`) ---
    (
        "If any one of these is true: all of these are met: the hour is 2 or less and the customer is elderly, "
        "or the amount is 90000 Taka or more, hold it as a social engineering scam and keep checking the rest.",
        {"any": [
            {"all": [
                {"fact": "txn.hour", "op": "lte", "value": 2},
                {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
            ]},
            {"fact": "event.amount", "op": "gte", "value": 90000},
        ]},
        None, False,
    ),
    (
        "If all of these are met: either the rail is NPSB or the rail is BEFTN, the customer is salaried, "
        "and the amount is 10000 Taka or more, hold it as mule activity and keep checking the rest.",
        {"all": [
            {"any": [
                {"fact": "event.rail", "op": "eq", "value": "NPSB"},
                {"fact": "event.rail", "op": "eq", "value": "BEFTN"},
            ]},
            {"fact": "event.customer.segment", "op": "eq", "value": "SALARIED"},
            {"fact": "event.amount", "op": "gte", "value": 10000},
        ]},
        None, False,
    ),
    (
        "If both of these are true: the customer is a student and either of these is true: "
        "the hour is 1 or less or the hour is 23 or more, hold it as mule activity and keep checking the rest.",
        {"all": [
            {"fact": "event.customer.segment", "op": "eq", "value": "STUDENT"},
            {"any": [
                {"fact": "txn.hour", "op": "lte", "value": 1},
                {"fact": "txn.hour", "op": "gte", "value": 23},
            ]},
        ]},
        None, False,
    ),
    # 5-level nesting, non-collision of card_count_10m<=100 with small_card_10m, Bangla, empty string, >32-bit & negative int
    (
        "If both it is not the case that either both it is not the case that the customer is elderly "
        "and the hour is 2 or less or the rail is RTGS and the amount is 5000000000000 Taka or more, "
        "hold it as mule activity and keep checking the rest.",
        {"all": [
            {"not": {"any": [
                {"all": [
                    {"not": {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"}},
                    {"fact": "txn.hour", "op": "lte", "value": 2},
                ]},
                {"fact": "event.rail", "op": "eq", "value": "RTGS"},
            ]}},
            {"fact": "event.amount", "op": "gte", "value": 5000000000000},
        ]},
        None, False,
    ),
    (
        "If the number of earlier card payments of the same card in the 10 minutes before this event is at most 100, "
        "approve it with no fraud reason and keep checking the rest.",
        {"fact": "f.card_count_10m", "op": "lte", "value": 100},
        None, False,
    ),
    (
        'If the memo contains any of these, ignoring case: "জরুরি", "" or the amount is more than -5, '
        "approve it with no fraud reason and keep checking the rest.",
        {"any": [
            {"fact": "event.memo", "op": "contains_any", "value": ["জরুরি", ""]},
            {"fact": "event.amount", "op": "gt", "value": -5},
        ]},
        None, False,
    ),
]

# ---- same-payee distinct-sender windows (P0.1): exact mapping, no default-N fallback
PAYEE = ("If the number of different accounts that sent to the same payee {w} is at least 3, "
         "hold it as mule activity and keep checking the rest.")
for _w, _fact in [
    ("in the 15 minutes before this one", "f.senders_15m"),
    ("in the 15 minutes before this one, counting this one", "f.senders_15m"),
    ("in the 30 minutes before this one", "f.cp_senders_30m"),
    ("in the 30 minutes before this one, counting this one", "f.cp_senders_30m"),
    ("in the 60 minutes before this one", "f.payers_60m"),
    ("in the 60 minutes before this one, not counting this one", "f.payers_60m"),
    ("in the 60 minutes before this one, counting this one", "f.senders_to_cp_60m"),
    ("in the 60 minutes before this one (counting this one)", "f.senders_to_cp_60m"),
    ("in the 45 minutes before this one", "unknown.window"),
    ("in the 15 minutes before this one, not counting this one", "unknown.window"),
]:
    CASES.append((PAYEE.format(w=_w), {"fact": _fact, "op": "gte", "value": 3}, None, None))

# texts that must raise CompileError (ambiguous / unparseable) instead of guessing
MUST_FAIL = [
    PAYEE.format(w=""),                                                    # no window -> no default-N
    PAYEE.format(w="in the 60 minutes before this one, counting this one, not counting this one"),
    "Hold it as mule activity.",                                           # no stop/continue phrase
    "If the amount is 5 Taka or more, keep checking the rest.",            # no decision / reason
]


def outcome_oracle(text):
    """Independent expectation of then/stop straight from the desk's fixed outcome words (Rule Language 1.7)."""
    low = text.lower()
    decision = "APPROVE" if "approve it" in low else "DECLINE" if "decline it" in low else "HOLD"
    reasons = {"account takeover": "ACCOUNT_TAKEOVER", "mule activity": "MULE_ACTIVITY",
               "social engineering scam": "SOCIAL_ENGINEERING_SCAM", "card testing": "CARD_TESTING",
               "dormant reactivation": "DORMANT_REACTIVATION"}
    reason = next((v for k, v in reasons.items() if k in low), "NONE")
    then = {"decision": decision, "reason": reason}
    if decision == "DECLINE":
        then["freeze"] = "freeze the account" in low
    stop = bool(re.search(r"(?:don't|do not) check any further rules", low))
    return then, stop


def main():
    bad = 0
    seen_facts: set[str] = set()
    for idx, case in enumerate(CASES, 1):
        text, want_when, want_then, want_stop = case
        if want_when is None:
            print(f"BAD TEST #{idx}: expected_when is required")
            bad += 1
            continue
        o_then, o_stop = outcome_oracle(text)
        want_then = o_then if want_then is None else want_then
        want_stop = o_stop if want_stop is None else want_stop
        if want_then != o_then or want_stop != o_stop:
            print(f"BAD TEST #{idx}: explicit then/stop disagree with the outcome words in the text")
            bad += 1
            continue
        try:
            got = compile_text(text)
        except Exception as e:  # noqa: BLE001
            print(f"ERR  #{idx}: {e}\n     {text[:110]}")
            bad += 1
            continue
        seen_facts.update(_facts(got["when"]))
        ok_when = got["when"] == want_when
        ok_then = got["then"] == want_then
        ok_stop = got["stop"] == want_stop
        ok = ok_when and ok_then and ok_stop
        if not ok:
            print(f"DIFF #{idx}: {text[:110]}")
            if not ok_when:
                print("   got when :", json.dumps(got["when"]))
                print("   want when:", json.dumps(want_when))
            if not ok_then:
                print("   got then :", got["then"], "want:", want_then)
            if not ok_stop:
                print("   got stop :", got["stop"], "want:", want_stop)
            bad += 1

    # Ambiguous / unparseable texts must raise CompileError, never guess
    for t in MUST_FAIL:
        try:
            got = compile_text(t)
            print("DIFF expected CompileError, got", json.dumps(got["when"]), "for:", t[:90])
            bad += 1
        except CompileError:
            pass

    # Verify compile_ruleset sorting, disabled filtering, and `reads` extraction
    rs_compiled = compile_ruleset({
        "version": "R-TEST",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-B", "priority": 10, "enabled": True, "text": CASES[1][0]},
            {"id": "R-A", "priority": 10, "enabled": True, "text": CASES[12][0]},
            {"id": "R-OFF", "priority": 1, "enabled": False, "text": CASES[9][0]},
        ],
    })
    if [r["id"] for r in rs_compiled["rules"]] != ["R-A", "R-B"]:
        print("DIFF ruleset priority/id tie-break:", [r["id"] for r in rs_compiled["rules"]])
        bad += 1
    if rs_compiled["reads"] != ["f.out_cnt_60m", "f.card_cnt_5m"]:
        print("DIFF ruleset reads:", rs_compiled["reads"])
        bad += 1

    missing_features = sorted(set(FEATURES) - seen_facts)
    missing_builtins = sorted(set(BUILTINS) - seen_facts)
    if missing_features:
        print("UNCOVERED FEATURES:", missing_features)
        bad += 1
    if missing_builtins:
        print("UNCOVERED BUILTINS:", missing_builtins)
        bad += 1

    print(f"tested {len(CASES)} rule cases | features covered: {len(FEATURES) - len(missing_features)}/{len(FEATURES)} "
          f"| builtins covered: {len(BUILTINS) - len(missing_builtins)}/{len(BUILTINS)} | problems: {bad}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
