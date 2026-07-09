# Bootstrap / rebind the FastAPI Agent Bot in Chatwoot.
#
# - Auto-discovers all accounts and inboxes (prints them for sanity).
# - Picks the bot's current account if set, else the latest non-system account.
# - Picks the first API-channel inbox in that account.
# - Creates or updates the AgentBotInbox linkage.
# - Prints exact lines you should paste into the connector .env.
#
# Re-run safe: idempotent.
#
# Usage:
#   docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml cp scripts\bootstrap_chatwoot_bot.rb rails:/tmp/bootstrap_bot.rb
#   docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml exec rails bundle exec rails runner /tmp/bootstrap_bot.rb

BOT_NAME     = 'Dify connector'
OUTGOING_URL = 'http://fastapi:8000/chatwoot/webhook'

puts '=== Accounts & inboxes (discovery) ==='
Account.all.each do |a|
  puts "Account #{a.id}: #{a.name}"
  a.inboxes.each do |i|
    puts "  inbox #{i.id}: #{i.name.inspect} [#{i.channel_type}]"
  end
end
puts ''

bot = AgentBot.find_or_create_by!(name: BOT_NAME) do |b|
  b.outgoing_url = OUTGOING_URL
end
puts "Bot: id=#{bot.id}, name=#{bot.name.inspect}, account_id=#{bot.account_id.inspect}, url=#{bot.outgoing_url}"

# Decide which account the bot should serve.
target_account_id = bot.account_id || Account.order(id: :desc).first&.id
abort 'No accounts exist — create one via UI signup first.' if target_account_id.nil?
account = Account.find(target_account_id)

# Pick every API-channel inbox in this account. Evolution API integration
# creates additional API inboxes (one per WhatsApp instance), and we want
# the bot to handle all of them.
api_inboxes = account.inboxes.where(channel_type: 'Channel::Api').to_a
abort "Account #{account.id} has no API-type inboxes — create one in UI (Settings → Inboxes → Add Inbox → API) or run setup_evolution_instance.py first." if api_inboxes.empty?

bot.update!(account_id: account.id, outgoing_url: OUTGOING_URL)

# Detach the bot from any inbox in a different account (stale from earlier bootstraps).
AgentBotInbox.where(agent_bot: bot).find_each do |abi|
  if abi.inbox.account_id != account.id
    puts "Cleaning up stale binding: inbox_id=#{abi.inbox_id} in account #{abi.inbox.account_id}"
    abi.destroy!
  end
end

bindings = []
api_inboxes.each do |inb|
  abi = AgentBotInbox.find_or_create_by!(inbox: inb, agent_bot: bot) { |x| x.status = 'active' }
  abi.update!(status: 'active') unless abi.active?

  # Evolution writes its self-webhook as http://localhost:8080/..., which from
  # inside the Chatwoot container points back at Chatwoot itself. Rewrite to
  # the docker service name so outbound replies reach Evolution.
  ch = inb.channel
  if ch.respond_to?(:webhook_url) && ch.webhook_url&.include?('localhost:8080')
    fixed = ch.webhook_url.sub('localhost:8080', 'evolution-api:8080')
    ch.update!(webhook_url: fixed)
    puts "  fixed webhook_url for inbox #{inb.id}: #{fixed}"
  end

  bindings << [inb, abi]
end

token = bot.access_token&.token
abort 'Bot has no access_token — Chatwoot did not generate one.' if token.nil?

puts ''
puts '==================== BOT READY ===================='
puts "Account:        #{account.id} (#{account.name})"
puts "Bot:            #{bot.id} (#{bot.name})"
puts 'Bound to inboxes:'
bindings.each do |inb, abi|
  puts "  - inbox #{inb.id} (#{inb.name.inspect}, type=#{inb.channel_type}) status=#{abi.status}"
end
puts ''
puts 'Paste these into the connector .env (replacing existing lines):'
puts "  CHATWOOT_ACCOUNT_ID=#{account.id}"
puts "  BOT_HMAC_TOKEN=#{token}"
puts ''
puts 'For inject_chatwoot_message.py choose any of the inboxes above:'
bindings.each do |inb, _|
  puts "  $env:INBOX_ID=#{inb.id}    # #{inb.name}"
end
puts '==================================================='
