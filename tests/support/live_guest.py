GUEST = """import socket,sys
server=socket.socket()
server.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
server.bind(('0.0.0.0',5555))
server.listen(8)
print('ready',flush=True)
while True:
    connection,_=server.accept()
    with connection: connection.sendall(sys.argv[1].encode())
"""
