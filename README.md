# Confluence-Automation-VV-AUT
Repositório para o desenvolvimento da Automação de Monitoramento, Extração e Envolvimento do serviço Confluence da Vivo

## Notificador do Power Automate

`work_flow_notifier.py` envia uma mensagem ao fluxo usando OAuth client credentials. Configure o gatilho HTTP do fluxo para permitir o service principal do aplicativo (em **Specific users in my tenant**, informe o object ID do service principal em **Allowed users**). O aplicativo precisa estar registrado no mesmo tenant do fluxo.

Defina estas variáveis de ambiente antes de executar o script:

- `POWER_AUTOMATE_URL`: URL HTTPS do gatilho do fluxo.
- `POWER_AUTOMATE_TENANT_ID`: ID do tenant do Microsoft Entra.
- `POWER_AUTOMATE_CLIENT_ID`: ID do aplicativo registrado.
- `POWER_AUTOMATE_CLIENT_SECRET`: segredo do aplicativo.

O script solicita um token para `https://service.flow.microsoft.com/.default`. Não armazene o segredo no código nem o envie para o repositório. A audiência pode ser diferente em nuvens governamentais; use a audiência correspondente ao seu ambiente.
