name = ENV.fetch('INSTANCE_NAME', 'supportbot')
old = Inbox.find_by(name: name)
if old
  puts "Removing stale inbox #{old.id} (#{old.name})"
  Inbox.transaction do
    old.conversations.find_each(&:destroy!)
    old.channel.destroy!
    old.destroy!
  end
  puts 'OK'
else
  puts "No stale #{name} inbox — nothing to do"
end
