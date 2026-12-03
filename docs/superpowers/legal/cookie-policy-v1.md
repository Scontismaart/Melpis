> Bozza italiana per revisione professionale. Verificare contro la release distribuita prima della pubblicazione.

# Cookie e tecnologie analoghe

Melpis usa le tecnologie qui descritte per consentire navigazione, sicurezza, accesso e preferenze richieste. Chi gestisce il servizio e come esercitare i diritti sono indicati nell'[informativa privacy](Informativa-privacy.md).

| Tecnologia | Finalità | Durata o rimozione |
| --- | --- | --- |
| `wa_at` e `wa_rt`, con variante `__Host-` nell'ambiente previsto | Sessione e rinnovo dell'autenticazione. HttpOnly e SameSite=Lax, Secure nella configurazione protetta | Cookie di sessione nel browser, cancellati al logout. Validità dei token verificata dal servizio |
| `wa_csrf`, con variante `__Host-` ove configurata | Protegge le operazioni dalla falsificazione di richieste | Sessione, rimosso al logout |
| `wa_oauth_verifier` e `wa_oauth_next` | Stato tecnico e destinazione del flusso di accesso Google | Dieci minuti nel flusso OAuth esaminato o rimozione al termine del flusso |
| `wa_signup_verifier`, `wa_signup_email`, `wa_signup_next`, `wa_signup_flow`, `wa_signup_capsule` e `wa_signup_code`, con variante protetta ove configurata | Sicurezza, continuità e completamento del flusso di registrazione | Fino a un'ora per i cookie di flusso e cinque minuti per il codice, o rimozione al termine ove prevista |
| `melpis_lang` | Conserva la lingua richiesta | Fino a un anno per il cookie. Preferenza locale rimovibile dal browser |
| Memoria locale | Lingua, tema, organizzazione selezionata, sincronizzazione del logout tra schede, stato lettura notifiche, bozza onboarding | Fino a sostituzione, rimozione dal browser o pulizia da parte dell'applicazione secondo la voce. La bozza può contenere dati immessi dall'utente |
| `gdpr_export_token` | Vincola il download autorizzato alla sessione e all'operazione | Fino a 15 minuti o consumo/rimozione del permesso |

Il cookie `melpis_demo_session` è emesso soltanto nel simulatore anonimo se l'ambiente demo è abilitato. Isola la sessione demo e dura fino a 24 ore. Verificarne l'eventuale presenza nel perimetro pubblicato. Le preferenze e la bozza non contengono token di sessione. L'inventario nel codice esaminato non ha evidenziato cookie di profilazione o analytics nelle pagine esaminate. La verifica di rete e archiviazione sulla release distribuita comprende configurazione edge, eventuali componenti esterni e i flussi scelti dall'utente come accesso Google e Checkout Stripe. Le relative pagine gestite dal fornitore riportano le sue condizioni e informative.

Le tecnologie strettamente necessarie e le preferenze espressamente richieste sono impiegate in base alle eccezioni applicabili. Prima dell'eventuale adozione di altri strumenti Melpis deve valutarne finalità, terze parti e durata e, quando richiesto, raccogliere un consenso valido e revocabile prima dell'uso. Puoi cancellare cookie e dati locali mediante le impostazioni del browser, con possibile perdita di sessione, preferenze o bozze. [Garante, linee guida cookie](https://www.garanteprivacy.it/home/docweb/-/docweb-display/docweb/9677876).
