# Quick snapshot of Chatwoot state for bot debugging.
#
#   docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml cp scripts\diag_chatwoot.rb rails:/tmp/diag.rb
#   docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml exec rails bundle exec rails runner /tmp/diag.rb

puts '=== Accounts ==='
Account.all.each { |a| puts "  id=#{a.id}, name=#{a.name.inspect}" }

puts ''
puts '=== Inboxes ==='
Inbox.all.each do |i|
  puts "  id=#{i.id}, name=#{i.name.inspect}, channel=#{i.channel_type}, account=#{i.account_id}"
end

puts ''
puts '=== Agent Bots ==='
AgentBot.all.each do |b|
  puts "  id=#{b.id}, name=#{b.name.inspect}, account=#{b.account_id.inspect}, url=#{b.outgoing_url}"
end

puts ''
puts '=== AgentBotInbox bindings ==='
if AgentBotInbox.count.zero?
  puts '  (NONE) — бот не привязан ни к одному inbox-у. Это и есть причина тишины.'
else
  AgentBotInbox.includes(:inbox, :agent_bot).each do |abi|
    puts "  bot=#{abi.agent_bot.name.inspect} → inbox=#{abi.inbox.name.inspect}(id=#{abi.inbox_id}) status=#{abi.status}"
  end
end

puts ''
puts '=== Last 5 conversations ==='
Conversation.order(id: :desc).limit(5).each do |c|
  puts "Conv #{c.id}: inbox_id=#{c.inbox_id} contact_id=#{c.contact_id} status=#{c.status} created=#{c.created_at}"
  c.messages.order(:id).each do |m|
    snippet = (m.content || '').gsub(/\s+/, ' ')[0, 80]
    puts "  msg #{m.id}: type=#{m.message_type} private=#{m.private} content=#{snippet.inspect}"
  end
end

puts ''
puts '=== Sidekiq queues ==='
begin
  stats = Sidekiq::Stats.new
  puts "  enqueued: #{stats.enqueued}, retries: #{stats.retry_size}, dead: #{stats.dead_size}"
  puts "  processed: #{stats.processed}, failed: #{stats.failed}"
  Sidekiq::Queue.all.each do |q|
    puts "  queue=#{q.name} size=#{q.size}"
  end
rescue StandardError => e
  puts "  Sidekiq stats unavailable: #{e.class}: #{e.message}"
end
