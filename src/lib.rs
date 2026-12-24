// src/lib.rs
#![no_std]

use soroban_sdk::{
    contract, contracterror, contractevent, contractimpl, contracttype, token, Address, Env,
};

const DAY_IN_LEDGERS: u32 = 17_280;
const TTL_THRESHOLD: u32 = 30 * DAY_IN_LEDGERS;
const TTL_EXTEND_TO: u32 = 90 * DAY_IN_LEDGERS;

#[contracterror]
#[derive(Copy, Clone, Debug, Eq, PartialEq, PartialOrd, Ord)]
#[repr(u32)]
pub enum Error {
    BadAmount = 1,
    BadParties = 2,
    NoInvoice = 3,
    BadState = 4,
    NotAllowed = 5,
    Overflow = 6,
}

#[contracttype]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum State {
    Created,
    Funded,
    Attested,
    Released,
    Refunded,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Invoice {
    pub invoice_id: u64,
    pub merchant: Address,
    pub payer: Address,
    pub agent: Address,
    pub token: Address,
    pub amount: i128,
    pub state: State,
}

#[contracttype]
#[derive(Clone)]
pub enum DataKey {
    NextId,
    Invoice(u64),
}

#[contractevent(data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Created {
    #[topic]
    pub invoice_id: u64,
    pub merchant: Address,
    pub payer: Address,
    pub agent: Address,
    pub token: Address,
    pub amount: i128,
}

#[contractevent(data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Funded {
    #[topic]
    pub invoice_id: u64,
    pub payer: Address,
    pub amount: i128,
}

#[contractevent(data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Attested {
    #[topic]
    pub invoice_id: u64,
    pub agent: Address,
}

#[contractevent(data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Released {
    #[topic]
    pub invoice_id: u64,
    pub merchant: Address,
    pub amount: i128,
}

#[contractevent(data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Refunded {
    #[topic]
    pub invoice_id: u64,
    pub payer: Address,
    pub amount: i128,
}

#[contract]
pub struct LunasEscrow;

#[contractimpl]
impl LunasEscrow {
    pub fn create_invoice(
        env: Env,
        merchant: Address,
        payer: Address,
        agent: Address,
        token: Address,
        amount: i128,
    ) -> Result<u64, Error> {
        merchant.require_auth();

        if amount <= 0 {
            return Err(Error::BadAmount);
        }
        if merchant == payer || merchant == agent || payer == agent {
            return Err(Error::BadParties);
        }

        let invoice_id = Self::next_id(&env)?;
        let invoice = Invoice {
            invoice_id,
            merchant: merchant.clone(),
            payer: payer.clone(),
            agent: agent.clone(),
            token: token.clone(),
            amount,
            state: State::Created,
        };
        Self::save(&env, &invoice);

        Created {
            invoice_id,
            merchant,
            payer,
            agent,
            token,
            amount,
        }
        .publish(&env);

        Ok(invoice_id)
    }

    pub fn fund_escrow(env: Env, invoice_id: u64, payer: Address) -> Result<(), Error> {
        payer.require_auth();

        let mut invoice = Self::load(&env, invoice_id)?;
        if payer != invoice.payer {
            return Err(Error::NotAllowed);
        }
        if invoice.state != State::Created {
            return Err(Error::BadState);
        }

        let contract = env.current_contract_address();
        token::TokenClient::new(&env, &invoice.token).transfer(
            &payer,
            &contract,
            &invoice.amount,
        );

        invoice.state = State::Funded;
        Self::save(&env, &invoice);

        Funded {
            invoice_id,
            payer,
            amount: invoice.amount,
        }
        .publish(&env);

        Ok(())
    }

    pub fn attest_delivery(env: Env, invoice_id: u64, agent: Address) -> Result<(), Error> {
        agent.require_auth();

        let mut invoice = Self::load(&env, invoice_id)?;
        if agent != invoice.agent {
            return Err(Error::NotAllowed);
        }
        if invoice.state != State::Funded {
            return Err(Error::BadState);
        }

        invoice.state = State::Attested;
        Self::save(&env, &invoice);

        Attested { invoice_id, agent }.publish(&env);

        Ok(())
    }

    pub fn release(env: Env, invoice_id: u64, merchant: Address) -> Result<(), Error> {
        merchant.require_auth();

        let mut invoice = Self::load(&env, invoice_id)?;
        if merchant != invoice.merchant {
            return Err(Error::NotAllowed);
        }
        if invoice.state != State::Attested {
            return Err(Error::BadState);
        }

        let contract = env.current_contract_address();
        token::TokenClient::new(&env, &invoice.token).transfer(
            &contract,
            &merchant,
            &invoice.amount,
        );

        invoice.state = State::Released;
        Self::save(&env, &invoice);

        Released {
            invoice_id,
            merchant,
            amount: invoice.amount,
        }
        .publish(&env);

        Ok(())
    }

    pub fn refund(env: Env, invoice_id: u64, actor: Address) -> Result<(), Error> {
        actor.require_auth();

        let mut invoice = Self::load(&env, invoice_id)?;
        let allowed = match invoice.state {
            State::Funded => actor == invoice.payer || actor == invoice.merchant,
            State::Attested => actor == invoice.agent,
            _ => return Err(Error::BadState),
        };
        if !allowed {
            return Err(Error::NotAllowed);
        }

        let contract = env.current_contract_address();
        token::TokenClient::new(&env, &invoice.token).transfer(
            &contract,
            &invoice.payer,
            &invoice.amount,
        );

        invoice.state = State::Refunded;
        let payer = invoice.payer.clone();
        let amount = invoice.amount;
        Self::save(&env, &invoice);

        Refunded {
            invoice_id,
            payer,
            amount,
        }
        .publish(&env);

        Ok(())
    }

    pub fn get_invoice(env: Env, invoice_id: u64) -> Result<Invoice, Error> {
        Self::load(&env, invoice_id)
    }
}

impl LunasEscrow {
    fn next_id(env: &Env) -> Result<u64, Error> {
        let id: u64 = env
            .storage()
            .instance()
            .get(&DataKey::NextId)
            .unwrap_or(1u64);
        let next = id.checked_add(1).ok_or(Error::Overflow)?;
        env.storage().instance().set(&DataKey::NextId, &next);
        env.storage()
            .instance()
            .extend_ttl(TTL_THRESHOLD, TTL_EXTEND_TO);
        Ok(id)
    }

    fn load(env: &Env, invoice_id: u64) -> Result<Invoice, Error> {
        env.storage()
            .persistent()
            .get(&DataKey::Invoice(invoice_id))
            .ok_or(Error::NoInvoice)
    }

    fn save(env: &Env, invoice: &Invoice) {
        let key = DataKey::Invoice(invoice.invoice_id);
        env.storage().persistent().set(&key, invoice);
        env.storage()
            .persistent()
            .extend_ttl(&key, TTL_THRESHOLD, TTL_EXTEND_TO);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use soroban_sdk::{
        testutils::{Address as _, Events},
        token::{StellarAssetClient, TokenClient},
        vec, Address, Env, Event, Val, Vec,
    };

    const AMOUNT: i128 = 10_000_000;

    fn setup(env: &Env) -> (Address, Address, Address, Address) {
        let merchant = Address::generate(env);
        let payer = Address::generate(env);
        let agent = Address::generate(env);
        let admin = Address::generate(env);
        let token_id = env.register_stellar_asset_contract_v2(admin).address();
        StellarAssetClient::new(env, &token_id).mint(&payer, &AMOUNT);
        (merchant, payer, agent, token_id)
    }

    fn assert_event(env: &Env, contract_id: &Address, topics: Vec<Val>, data: Val) {
        assert_eq!(
            env.events().all().filter_by_contract(contract_id),
            vec![env, (contract_id.clone(), topics, data)]
        );
    }

    #[test]
    fn test_full_flow_release() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, token_id) = setup(&env);
        let token_client = TokenClient::new(&env, &token_id);

        let id = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        assert_eq!(id, 1);

        let ev = Created {
            invoice_id: id,
            merchant: merchant.clone(),
            payer: payer.clone(),
            agent: agent.clone(),
            token: token_id.clone(),
            amount: AMOUNT,
        };
        assert_event(&env, &contract_id, ev.topics(&env), ev.data(&env));

        assert_eq!(
            client.get_invoice(&id),
            Invoice {
                invoice_id: id,
                merchant: merchant.clone(),
                payer: payer.clone(),
                agent: agent.clone(),
                token: token_id.clone(),
                amount: AMOUNT,
                state: State::Created,
            }
        );
        assert_eq!(token_client.balance(&payer), AMOUNT);
        assert_eq!(token_client.balance(&contract_id), 0);

        client.fund_escrow(&id, &payer);
        let ev = Funded {
            invoice_id: id,
            payer: payer.clone(),
            amount: AMOUNT,
        };
        assert_event(&env, &contract_id, ev.topics(&env), ev.data(&env));
        assert_eq!(client.get_invoice(&id).state, State::Funded);
        assert_eq!(token_client.balance(&payer), 0);
        assert_eq!(token_client.balance(&contract_id), AMOUNT);

        client.attest_delivery(&id, &agent);
        let ev = Attested {
            invoice_id: id,
            agent: agent.clone(),
        };
        assert_event(&env, &contract_id, ev.topics(&env), ev.data(&env));
        assert_eq!(client.get_invoice(&id).state, State::Attested);

        client.release(&id, &merchant);
        let ev = Released {
            invoice_id: id,
            merchant: merchant.clone(),
            amount: AMOUNT,
        };
        assert_event(&env, &contract_id, ev.topics(&env), ev.data(&env));
        assert_eq!(client.get_invoice(&id).state, State::Released);
        assert_eq!(token_client.balance(&merchant), AMOUNT);
        assert_eq!(token_client.balance(&contract_id), 0);
    }

    #[test]
    fn test_refund_before_attestation() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, token_id) = setup(&env);
        let token_client = TokenClient::new(&env, &token_id);

        let id = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        client.fund_escrow(&id, &payer);

        client.refund(&id, &payer);
        let ev = Refunded {
            invoice_id: id,
            payer: payer.clone(),
            amount: AMOUNT,
        };
        assert_event(&env, &contract_id, ev.topics(&env), ev.data(&env));
        assert_eq!(client.get_invoice(&id).state, State::Refunded);
        assert_eq!(token_client.balance(&payer), AMOUNT);
        assert_eq!(token_client.balance(&contract_id), 0);

        assert_eq!(client.try_release(&id, &merchant), Err(Ok(Error::BadState)));
        assert_eq!(client.try_refund(&id, &payer), Err(Ok(Error::BadState)));
    }

    #[test]
    fn test_attestation_only_agent() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, token_id) = setup(&env);

        let id = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        client.fund_escrow(&id, &payer);

        let outsider = Address::generate(&env);
        assert_eq!(
            client.try_attest_delivery(&id, &outsider),
            Err(Ok(Error::NotAllowed))
        );
        assert_eq!(
            client.try_attest_delivery(&id, &merchant),
            Err(Ok(Error::NotAllowed))
        );
        assert_eq!(
            client.try_attest_delivery(&id, &payer),
            Err(Ok(Error::NotAllowed))
        );
        assert_eq!(client.get_invoice(&id).state, State::Funded);

        client.attest_delivery(&id, &agent);
        assert_eq!(client.get_invoice(&id).state, State::Attested);
    }

    #[test]
    fn test_refund_after_attestation_only_agent() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, token_id) = setup(&env);
        let token_client = TokenClient::new(&env, &token_id);

        let id = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        client.fund_escrow(&id, &payer);
        client.attest_delivery(&id, &agent);

        assert_eq!(client.try_refund(&id, &payer), Err(Ok(Error::NotAllowed)));
        assert_eq!(client.try_refund(&id, &merchant), Err(Ok(Error::NotAllowed)));
        assert_eq!(client.get_invoice(&id).state, State::Attested);

        client.refund(&id, &agent);
        let ev = Refunded {
            invoice_id: id,
            payer: payer.clone(),
            amount: AMOUNT,
        };
        assert_event(&env, &contract_id, ev.topics(&env), ev.data(&env));
        assert_eq!(client.get_invoice(&id).state, State::Refunded);
        assert_eq!(token_client.balance(&payer), AMOUNT);
        assert_eq!(token_client.balance(&contract_id), 0);
    }

    #[test]
    fn test_invalid_transitions() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, token_id) = setup(&env);

        let id = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        let stranger = Address::generate(&env);

        assert_eq!(
            client.try_attest_delivery(&id, &agent),
            Err(Ok(Error::BadState))
        );
        assert_eq!(client.try_release(&id, &merchant), Err(Ok(Error::BadState)));
        assert_eq!(client.try_refund(&id, &payer), Err(Ok(Error::BadState)));
        assert_eq!(
            client.try_fund_escrow(&id, &stranger),
            Err(Ok(Error::NotAllowed))
        );

        client.fund_escrow(&id, &payer);
        assert_eq!(
            client.try_fund_escrow(&id, &payer),
            Err(Ok(Error::BadState))
        );
        assert_eq!(client.try_release(&id, &merchant), Err(Ok(Error::BadState)));

        client.attest_delivery(&id, &agent);
        assert_eq!(
            client.try_release(&id, &stranger),
            Err(Ok(Error::NotAllowed))
        );
        client.release(&id, &merchant);

        assert_eq!(client.try_release(&id, &merchant), Err(Ok(Error::BadState)));
        assert_eq!(client.try_refund(&id, &agent), Err(Ok(Error::BadState)));
        assert_eq!(
            client.try_attest_delivery(&id, &agent),
            Err(Ok(Error::BadState))
        );
    }

    #[test]
    fn test_create_invoice_validation_and_ids() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, token_id) = setup(&env);

        assert_eq!(
            client.try_create_invoice(&merchant, &payer, &agent, &token_id, &0),
            Err(Ok(Error::BadAmount))
        );
        assert_eq!(
            client.try_create_invoice(&merchant, &payer, &agent, &token_id, &-1),
            Err(Ok(Error::BadAmount))
        );
        assert_eq!(
            client.try_create_invoice(&merchant, &merchant, &agent, &token_id, &AMOUNT),
            Err(Ok(Error::BadParties))
        );
        assert_eq!(
            client.try_create_invoice(&merchant, &payer, &merchant, &token_id, &AMOUNT),
            Err(Ok(Error::BadParties))
        );
        assert_eq!(
            client.try_create_invoice(&merchant, &payer, &payer, &token_id, &AMOUNT),
            Err(Ok(Error::BadParties))
        );

        let first = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        let second = client.create_invoice(&merchant, &payer, &agent, &token_id, &AMOUNT);
        assert_eq!(first, 1);
        assert_eq!(second, 2);
    }

    #[test]
    fn test_unknown_invoice() {
        let env = Env::default();
        env.mock_all_auths();
        let contract_id = env.register(LunasEscrow, ());
        let client = LunasEscrowClient::new(&env, &contract_id);
        let (merchant, payer, agent, _token_id) = setup(&env);

        let missing = 42u64;
        assert_eq!(client.try_get_invoice(&missing), Err(Ok(Error::NoInvoice)));
        assert_eq!(
            client.try_fund_escrow(&missing, &payer),
            Err(Ok(Error::NoInvoice))
        );
        assert_eq!(
            client.try_attest_delivery(&missing, &agent),
            Err(Ok(Error::NoInvoice))
        );
        assert_eq!(
            client.try_release(&missing, &merchant),
            Err(Ok(Error::NoInvoice))
        );
        assert_eq!(
            client.try_refund(&missing, &merchant),
            Err(Ok(Error::NoInvoice))
        );
    }
}
